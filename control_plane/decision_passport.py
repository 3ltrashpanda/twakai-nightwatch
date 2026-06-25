"""
DecisionPassport — immutable audit record spanning every routing decision.

Every trade attempt (paper, preview, or live) gets a decision_id that
tracks it from market input → risk gate → TWAK quote/preview/sign →
BSC settlement → realized P/L.

ProofOfRestraint records risk refusals with counterfactual context.

PassportStore is SQLite-backed at user_data/agent/decision_passports.sqlite.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path


_SCHEMA = """
CREATE TABLE IF NOT EXISTS decision_passports (
    decision_id  TEXT PRIMARY KEY,
    mode         TEXT NOT NULL,
    created_at   INTEGER NOT NULL,
    pair         TEXT NOT NULL,
    chain        TEXT NOT NULL DEFAULT 'bsc',
    route_action TEXT NOT NULL DEFAULT 'skip',
    route_reason TEXT NOT NULL DEFAULT '',
    risk_status  TEXT NOT NULL DEFAULT 'pending',
    twak_status  TEXT NOT NULL DEFAULT 'pending',
    bsc_status   TEXT NOT NULL DEFAULT 'pending',
    pnl_status   TEXT NOT NULL DEFAULT 'open',
    full_json    TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_passports_created
    ON decision_passports (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_passports_pair
    ON decision_passports (pair, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_passports_mode_action
    ON decision_passports (mode, route_action, created_at DESC);

CREATE TABLE IF NOT EXISTS proof_of_restraint (
    restraint_id               TEXT PRIMARY KEY,
    decision_id                TEXT NOT NULL,
    created_at                 INTEGER NOT NULL,
    reason                     TEXT NOT NULL,
    gate                       TEXT NOT NULL,
    pair                       TEXT NOT NULL DEFAULT '',
    would_have_traded_notional REAL NOT NULL DEFAULT 0,
    shadow_outcome_json        TEXT NOT NULL DEFAULT '{}',
    money_protected_estimate   REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_restraints_created
    ON proof_of_restraint (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_restraints_decision
    ON proof_of_restraint (decision_id);
CREATE INDEX IF NOT EXISTS idx_restraints_gate
    ON proof_of_restraint (gate, created_at DESC);
"""


def _open_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    return conn


class PassportStore:
    """SQLite-backed store for decision passports and proof-of-restraint records."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._init()

    def _init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(_open_db(self.db_path)) as conn:
            conn.executescript(_SCHEMA)
            conn.commit()

    # ------------------------------------------------------------------
    # Decision Passport CRUD
    # ------------------------------------------------------------------

    def create(
        self,
        *,
        mode: str,
        pair: str,
        chain: str = "bsc",
        route_action: str = "skip",
        route_reason: str = "",
        fingerprint_match: dict | None = None,
        strategy_votes: list | None = None,
        market_inputs: list | None = None,
        portfolio_before: dict | None = None,
        risk_status: str = "pending",
        twak_status: str = "pending",
        bsc_status: str = "pending",
        pnl_status: str = "open",
    ) -> dict:
        """Create a new passport and return its dict."""
        now = int(time.time())
        raw = f"{now}|{mode}|{pair}|{uuid.uuid4()}"
        decision_id = hashlib.sha256(raw.encode()).hexdigest()[:24]
        passport = {
            "decision_id": decision_id,
            "mode": mode,
            "created_at": now,
            "pair": pair,
            "chain": chain,
            "route_action": route_action,
            "route_reason": route_reason,
            "risk_status": risk_status,
            "twak_status": twak_status,
            "bsc_status": bsc_status,
            "pnl_status": pnl_status,
            "market_inputs": market_inputs or [],
            "fingerprint_match": fingerprint_match or {},
            "strategy_votes": strategy_votes or [],
            "risk_gates": [],
            "x402_calls": [],
            "twak_quote": {},
            "twak_preview": {},
            "twak_execution": {},
            "bsc_receipt": {},
            "portfolio_before": portfolio_before or {},
            "portfolio_after": {},
            "pnl": {},
            "rejection_reason": None,
            "position_id": None,
        }
        self._write_row(passport)
        return passport

    def update(self, decision_id: str, **patches) -> dict:
        """Patch fields on an existing passport. Returns the updated passport dict."""
        passport = self.get(decision_id)
        if passport is None:
            raise ValueError(f"passport not found: {decision_id}")
        scalar_fields = {
            "route_action", "route_reason", "risk_status", "twak_status",
            "bsc_status", "pnl_status", "rejection_reason", "position_id",
        }
        dict_fields = {
            "twak_quote", "twak_preview", "twak_execution", "bsc_receipt",
            "portfolio_after", "pnl", "fingerprint_match",
        }
        list_fields = {"risk_gates", "x402_calls", "strategy_votes", "market_inputs"}
        for k, v in patches.items():
            if k not in scalar_fields | dict_fields | list_fields:
                raise ValueError(f"unknown passport field: {k}")
            passport[k] = v
        self._write_row(passport)
        return passport

    def get(self, decision_id: str) -> dict | None:
        with closing(_open_db(self.db_path)) as conn:
            row = conn.execute(
                "SELECT full_json FROM decision_passports WHERE decision_id=?",
                (decision_id,),
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["full_json"])

    def list(
        self,
        *,
        limit: int = 50,
        mode: str | None = None,
        pair: str | None = None,
        route_action: str | None = None,
    ) -> list[dict]:
        clauses: list[str] = []
        params: list = []
        if mode:
            clauses.append("mode=?")
            params.append(mode)
        if pair:
            clauses.append("pair=?")
            params.append(pair)
        if route_action:
            clauses.append("route_action=?")
            params.append(route_action)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(min(int(limit), 200))
        sql = (
            f"SELECT full_json FROM decision_passports {where} "
            "ORDER BY created_at DESC LIMIT ?"
        )
        with closing(_open_db(self.db_path)) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [json.loads(r["full_json"]) for r in rows]

    def summary(self) -> dict:
        """Aggregate counts and P/L across all passports."""
        with closing(_open_db(self.db_path)) as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) as total,
                    SUM(CASE WHEN route_action='enter' THEN 1 ELSE 0 END) as entered,
                    SUM(CASE WHEN route_action='skip' THEN 1 ELSE 0 END) as skipped,
                    SUM(CASE WHEN route_action='reject' THEN 1 ELSE 0 END) as rejected,
                    SUM(CASE WHEN mode='paper' THEN 1 ELSE 0 END) as paper_count,
                    SUM(CASE WHEN mode='live' THEN 1 ELSE 0 END) as live_count,
                    SUM(CASE WHEN bsc_status='verified' THEN 1 ELSE 0 END) as settled
                FROM decision_passports
                """
            ).fetchone()
        return dict(row) if row else {}

    # ------------------------------------------------------------------
    # Proof of Restraint
    # ------------------------------------------------------------------

    def record_restraint(
        self,
        *,
        decision_id: str,
        reason: str,
        gate: str,
        pair: str = "",
        would_have_traded_notional: float = 0.0,
        money_protected_estimate: float = 0.0,
    ) -> dict:
        now = int(time.time())
        restraint_id = hashlib.sha256(
            f"{now}|{decision_id}|{gate}|{reason}".encode()
        ).hexdigest()[:24]
        record = {
            "restraint_id": restraint_id,
            "decision_id": decision_id,
            "created_at": now,
            "reason": reason,
            "gate": gate,
            "pair": pair,
            "would_have_traded_notional": round(float(would_have_traded_notional), 6),
            "shadow_outcome_json": {},
            "money_protected_estimate": round(float(money_protected_estimate), 6),
        }
        with closing(_open_db(self.db_path)) as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO proof_of_restraint
                    (restraint_id, decision_id, created_at, reason, gate, pair,
                     would_have_traded_notional, shadow_outcome_json, money_protected_estimate)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["restraint_id"],
                    record["decision_id"],
                    record["created_at"],
                    record["reason"],
                    record["gate"],
                    record["pair"],
                    record["would_have_traded_notional"],
                    "{}",
                    record["money_protected_estimate"],
                ),
            )
            conn.commit()
        return record

    def list_restraints(
        self, *, limit: int = 100, pair: str | None = None, gate: str | None = None
    ) -> list[dict]:
        clauses: list[str] = []
        params: list = []
        if pair:
            clauses.append("pair=?")
            params.append(pair)
        if gate:
            clauses.append("gate=?")
            params.append(gate)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(min(int(limit), 500))
        with closing(_open_db(self.db_path)) as conn:
            rows = conn.execute(
                f"SELECT * FROM proof_of_restraint {where} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        results = []
        for row in rows:
            d = dict(row)
            try:
                d["shadow_outcome_json"] = json.loads(d.get("shadow_outcome_json") or "{}")
            except (json.JSONDecodeError, TypeError):
                d["shadow_outcome_json"] = {}
            results.append(d)
        return results

    def restraint_summary(self) -> dict:
        with closing(_open_db(self.db_path)) as conn:
            totals = conn.execute(
                """
                SELECT
                    COUNT(*) as total_restraints,
                    SUM(money_protected_estimate) as total_protected_usd
                FROM proof_of_restraint
                """
            ).fetchone()
            gate_rows = conn.execute(
                """
                SELECT gate, COUNT(*) as n, SUM(money_protected_estimate) as protected_usd
                FROM proof_of_restraint
                GROUP BY gate ORDER BY n DESC
                """
            ).fetchall()
        return {
            "total_restraints": totals["total_restraints"] or 0,
            "total_protected_usd": round(totals["total_protected_usd"] or 0.0, 4),
            "by_gate": [dict(r) for r in gate_rows],
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _write_row(self, passport: dict) -> None:
        with closing(_open_db(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO decision_passports
                    (decision_id, mode, created_at, pair, chain,
                     route_action, route_reason,
                     risk_status, twak_status, bsc_status, pnl_status, full_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(decision_id) DO UPDATE SET
                    route_action=excluded.route_action,
                    route_reason=excluded.route_reason,
                    risk_status=excluded.risk_status,
                    twak_status=excluded.twak_status,
                    bsc_status=excluded.bsc_status,
                    pnl_status=excluded.pnl_status,
                    full_json=excluded.full_json
                """,
                (
                    passport["decision_id"],
                    passport["mode"],
                    passport["created_at"],
                    passport["pair"],
                    passport.get("chain", "bsc"),
                    passport.get("route_action", "skip"),
                    passport.get("route_reason", ""),
                    passport.get("risk_status", "pending"),
                    passport.get("twak_status", "pending"),
                    passport.get("bsc_status", "pending"),
                    passport.get("pnl_status", "open"),
                    json.dumps(passport, separators=(",", ":"), sort_keys=True),
                ),
            )
            conn.commit()
