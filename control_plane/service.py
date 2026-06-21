from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import time

from control_plane.models import (
    AutonomyLevel,
    CompetitionPolicy,
    ControlState,
    HeartbeatProof,
    RiskPolicy,
    SalaryPolicy,
)
from event_pipeline.competition_loop import build_competition_loop


class ControlPlane:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.state_dir = root / "user_data" / "agent"
        self.state_path = self.state_dir / "control_state.json"
        self.ledger_path = self.state_dir / "salary_ledger.jsonl"
        self.heartbeat_path = self.state_dir / "heartbeats.jsonl"
        self.competition_loop_path = self.state_dir / "competition_loop.json"
        self.route_path = root / "user_data" / "signals" / "router" / "route_snapshot.json"
        self.intent_path = root / "user_data" / "signals" / "router" / "trade_intents.jsonl"
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def load_state(self) -> ControlState:
        if not self.state_path.exists():
            state = ControlState(updated_at=int(time.time()))
            self.save_state(state)
            return state
        payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        payload["salary"] = SalaryPolicy(**payload.get("salary", {}))
        payload["competition"] = CompetitionPolicy(**payload.get("competition", {}))
        risk_payload = payload.get("risk", {})
        legacy_stop = risk_payload.pop("stop_loss_pct", None)
        if legacy_stop is not None and "max_strategy_stop_loss_pct" not in risk_payload:
            # The legacy value was a fixed stop, not a cap. Preserve the new
            # strategy-directed default instead of accidentally rejecting wider
            # strategy stops that still fit the portfolio drawdown ceiling.
            risk_payload["max_strategy_stop_loss_pct"] = 5.0
        risk_payload.setdefault("operational_drawdown_stop_pct", 10.0)
        payload["risk"] = RiskPolicy(**risk_payload)
        return ControlState(**payload)

    def save_state(self, state: ControlState) -> None:
        state.updated_at = int(time.time())
        self.state_path.write_text(
            json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="ascii",
        )

    def set_autonomy(self, requested: str) -> ControlState:
        level = AutonomyLevel.parse(requested)
        state = self.load_state()
        if level >= AutonomyLevel.ARM and state.emergency_stop:
            raise ValueError("arm and execute are blocked while emergency stop is active")
        if level == AutonomyLevel.EXECUTE:
            if not state.live_execution_authorized:
                raise ValueError("execute requires explicit live authorization")
        state.autonomy_level = level.name.lower()
        self.save_state(state)
        state_dict = state.to_dict()
        self.append_ledger(
            "autonomy_change",
            0.0,
            {
                "autonomy_level": state.autonomy_level,
                "config_hash": hashlib.sha256(
                    json.dumps(state_dict, sort_keys=True).encode()
                ).hexdigest(),
            },
        )
        return state

    def set_emergency_stop(self, active: bool) -> ControlState:
        state = self.load_state()
        state.emergency_stop = bool(active)
        if state.emergency_stop and AutonomyLevel.parse(state.autonomy_level) > AutonomyLevel.PAY:
            state.autonomy_level = "pay"
        self.save_state(state)
        self.append_ledger(
            "emergency_stop",
            0.0,
            {"active": state.emergency_stop},
        )
        return state

    def set_live_execution_authorized(self, authorized: bool) -> ControlState:
        state = self.load_state()
        enabled = bool(authorized)
        if enabled and state.emergency_stop:
            raise ValueError("live authorization is blocked while emergency stop is active")
        state.live_execution_authorized = enabled
        if not enabled and AutonomyLevel.parse(state.autonomy_level) == AutonomyLevel.EXECUTE:
            state.autonomy_level = "arm"
        self.save_state(state)
        state_dict = state.to_dict()
        self.append_ledger(
            "live_execution_authorization",
            0.0,
            {
                "live_execution_authorized": state.live_execution_authorized,
                "autonomy_level": state.autonomy_level,
                "config_hash": hashlib.sha256(
                    json.dumps(state_dict, sort_keys=True).encode()
                ).hexdigest(),
            },
        )
        return state

    def set_risk_policy(self, updates: dict) -> ControlState:
        validators = {
            "max_risk_per_trade_pct": (0.05, 5.0, float),
            "max_daily_loss_pct": (0.25, 15.0, float),
            "operational_drawdown_stop_pct": (1.0, 15.0, float),
            "max_total_exposure_pct": (1.0, 100.0, float),
            "max_open_positions": (1, 20, int),
            "max_strategy_stop_loss_pct": (0.1, 15.0, float),
            "max_slippage_bps": (1, 500, int),
            "minimum_confidence": (0.5, 0.99, float),
            "loss_cooldown_minutes": (0, 1440, int),
        }
        if not updates:
            raise ValueError("risk policy update is required")
        unknown = sorted(set(updates) - set(validators))
        if unknown:
            raise ValueError(f"unknown risk setting: {unknown[0]}")

        state = self.load_state()
        changed = {}
        for name, raw_value in updates.items():
            minimum, maximum, value_type = validators[name]
            try:
                value = value_type(raw_value)
            except (TypeError, ValueError) as error:
                raise ValueError(f"{name} must be numeric") from error
            if not minimum <= value <= maximum:
                raise ValueError(f"{name} must be between {minimum} and {maximum}")
            if (
                name == "operational_drawdown_stop_pct"
                and value > state.risk.max_drawdown_pct
            ):
                raise ValueError(
                    "operational drawdown stop cannot exceed immutable "
                    f"{state.risk.max_drawdown_pct}% ceiling"
                )
            setattr(state.risk, name, value)
            changed[name] = value
        self.save_state(state)
        state_dict = state.to_dict()
        changed["config_hash"] = hashlib.sha256(
            json.dumps(state_dict, sort_keys=True).encode()
        ).hexdigest()
        self.append_ledger("risk_policy_change", 0.0, changed)
        return state

    def validate_strategy_stop(self, strategy_stop_loss_pct: float) -> float:
        state = self.load_state()
        stop = abs(float(strategy_stop_loss_pct))
        ceiling = min(
            state.risk.max_strategy_stop_loss_pct,
            state.risk.operational_drawdown_stop_pct,
            state.risk.max_drawdown_pct,
        )
        if stop <= 0:
            raise ValueError("strategy stop loss must be positive")
        if stop > ceiling:
            raise ValueError(
                f"strategy stop loss {stop}% exceeds risk ceiling {ceiling}%"
            )
        return stop

    def validate_projected_drawdown(self, projected_drawdown_pct: float) -> float:
        state = self.load_state()
        drawdown = abs(float(projected_drawdown_pct))
        effective_stop = min(
            state.risk.operational_drawdown_stop_pct,
            state.risk.max_drawdown_pct,
        )
        if drawdown > effective_stop:
            raise ValueError(
                f"projected drawdown {drawdown}% exceeds operational "
                f"{effective_stop}% stop; immutable ceiling is "
                f"{state.risk.max_drawdown_pct}%"
            )
        return drawdown

    def record_x402_spend(
        self,
        amount_usd: float,
        *,
        decision_id: str,
        resource_url: str,
    ) -> dict:
        state = self.load_state()
        if AutonomyLevel.parse(state.autonomy_level) < AutonomyLevel.PAY:
            raise ValueError("x402 payments require autonomy level pay or higher")
        if amount_usd <= 0:
            raise ValueError("x402 amount must be positive")
        if amount_usd > state.salary.x402_per_call_cap_usd:
            raise ValueError("x402 payment exceeds per-call salary cap")
        spending = self.today_spending()
        if spending["x402_usd"] + amount_usd > state.salary.x402_daily_cap_usd:
            raise ValueError("x402 payment exceeds daily salary cap")
        return self.append_ledger(
            "x402_spend",
            amount_usd,
            {"decision_id": decision_id, "resource_url": resource_url},
        )

    def append_ledger(self, entry_type: str, amount_usd: float, metadata: dict) -> dict:
        entry = {
            "entry_id": hashlib.sha256(
                f"{time.time_ns()}|{entry_type}|{amount_usd}".encode("ascii")
            ).hexdigest()[:24],
            "timestamp": int(time.time()),
            "type": entry_type,
            "amount_usd": round(float(amount_usd), 8),
            "metadata": metadata,
        }
        with self.ledger_path.open("a", encoding="ascii") as handle:
            handle.write(json.dumps(entry, separators=(",", ":"), sort_keys=True))
            handle.write("\n")
        return entry

    def today_spending(self) -> dict[str, float]:
        today = datetime.now(timezone.utc).date()
        totals = {"x402_usd": 0.0, "execution_usd": 0.0}
        for entry in self._read_jsonl(self.ledger_path):
            timestamp = int(entry.get("timestamp", 0))
            if datetime.fromtimestamp(timestamp, timezone.utc).date() != today:
                continue
            if entry.get("type") == "x402_spend":
                totals["x402_usd"] += float(entry.get("amount_usd", 0.0))
            if entry.get("type") == "execution_spend":
                totals["execution_usd"] += float(entry.get("amount_usd", 0.0))
        return {key: round(value, 8) for key, value in totals.items()}

    def today_trade_count(self) -> int:
        today = datetime.now(timezone.utc).date()
        count = 0
        for entry in self._read_jsonl(self.ledger_path):
            timestamp = int(entry.get("timestamp", 0))
            if datetime.fromtimestamp(timestamp, timezone.utc).date() != today:
                continue
            if entry.get("type") == "trade_execution":
                count += 1
        return count

    @staticmethod
    def reserve_allows(
        portfolio_value_usd: float,
        proposed_outflow_usd: float,
        minimum_reserve_usd: float,
    ) -> bool:
        if proposed_outflow_usd < 0:
            raise ValueError("proposed outflow cannot be negative")
        return portfolio_value_usd - proposed_outflow_usd >= minimum_reserve_usd

    def dashboard_state(self) -> dict:
        state = self.load_state()
        route = self._read_json(self.route_path)
        spending = self.today_spending()
        daily_trade_count = self.today_trade_count()
        routes = route.get("routes", {})
        action_counts: dict[str, int] = {}
        policy_counts: dict[str, int] = {}
        reason_counts: dict[str, int] = {}
        for strategies in routes.values():
            for details in strategies.values():
                action = str(details.get("action", "unknown"))
                policy = str(details.get("policy_decision", "unrated"))
                reason = str(details.get("reason", "unspecified"))
                action_counts[action] = action_counts.get(action, 0) + 1
                policy_counts[policy] = policy_counts.get(policy, 0) + 1
                reason_counts[reason] = reason_counts.get(reason, 0) + 1
        intents = self._read_jsonl(self.intent_path)
        heartbeats = self._read_jsonl(self.heartbeat_path)
        salary = asdict(state.salary)
        salary["x402_remaining_usd"] = round(
            state.salary.x402_daily_cap_usd - spending["x402_usd"],
            8,
        )
        salary["execution_remaining_usd"] = round(
            state.salary.execution_daily_cap_usd - spending["execution_usd"],
            8,
        )
        competition_loop = build_competition_loop(self.root)
        self._write_json(self.competition_loop_path, competition_loop)
        return {
            "state": state.to_dict(),
            "salary": salary,
            "risk": asdict(state.risk),
            "competition": {
                **asdict(state.competition),
                "daily_trade_count": daily_trade_count,
                "daily_trade_requirement_met": (
                    daily_trade_count >= state.competition.minimum_daily_trades
                ),
                "trades_remaining": max(
                    state.competition.minimum_daily_trades - daily_trade_count,
                    0,
                ),
                "portfolio_value_usd": None,
                "reserve_status": "unverified",
            },
            "spending": spending,
            "route": {
                "generated_at": int(route.get("generated_at", 0)),
                "market_data_at": int(route.get("market_data_at", 0)),
                "trade_intent_count": int(route.get("trade_intent_count", 0)),
                "pairs": sorted(routes),
                "action_counts": action_counts,
                "policy_counts": policy_counts,
                "reason_counts": reason_counts,
            },
            "intents": intents[-20:],
            "heartbeats": heartbeats[-12:][::-1],
            "ledger": self._read_jsonl(self.ledger_path)[-30:][::-1],
            "competition_loop": competition_loop,
        }

    def create_heartbeat(self, *, sign: bool = True) -> HeartbeatProof:
        state = self.load_state()
        route = self._read_json(self.route_path)
        spending = self.today_spending()
        created_at = int(time.time())
        payload = {
            "created_at": created_at,
            "chain": state.chain,
            "address": state.wallet_address,
            "autonomy_level": state.autonomy_level,
            "emergency_stop": state.emergency_stop,
            "live_execution_authorized": state.live_execution_authorized,
            "route_generated_at": int(route.get("generated_at", 0)),
            "market_data_at": int(route.get("market_data_at", 0)),
            "trade_intent_count": int(route.get("trade_intent_count", 0)),
            "daily_salary_usd": state.salary.daily_salary_usd,
            "x402_spent_today_usd": spending["x402_usd"],
            "execution_spent_today_usd": spending["execution_usd"],
        }
        canonical = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        heartbeat_id = hashlib.sha256(canonical.encode("ascii")).hexdigest()[:24]
        message = f"TwakAI heartbeat {heartbeat_id} {canonical}"
        signature = ""
        signed = False
        if sign:
            signature = self._sign_message(message)
            signed = bool(signature)
        proof = HeartbeatProof(
            heartbeat_id=heartbeat_id,
            message=message,
            signature=signature,
            signed=signed,
            **payload,
        )
        with self.heartbeat_path.open("a", encoding="ascii") as handle:
            handle.write(json.dumps(proof.to_dict(), separators=(",", ":"), sort_keys=True))
            handle.write("\n")
        return proof

    def quote_x402(self, url: str) -> dict:
        if not url:
            raise ValueError("x402 URL is required")
        result = subprocess.run(
            ["twak", "x402", "quote", url, "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        output = result.stdout.strip() or result.stderr.strip()
        try:
            payload = json.loads(output)
        except json.JSONDecodeError as error:
            raise RuntimeError(output or "TWAK returned no x402 quote") from error
        if result.returncode != 0 or payload.get("success") is False:
            raise ValueError(
                str(payload.get("message") or payload.get("error") or "x402 quote failed")
            )
        self.append_ledger(
            "x402_quote",
            0.0,
            {
                "resource_url": url,
                "offers": len(payload.get("accepts", [])),
            },
        )
        return payload

    def _sign_message(self, message: str) -> str:
        result = subprocess.run(
            [
                "twak",
                "wallet",
                "sign-message",
                "--chain",
                "bsc",
                "--message",
                message,
                "--json",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        payload = json.loads(result.stdout)
        return str(payload.get("signature", ""))

    @staticmethod
    def _read_json(path: Path) -> dict:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict]:
        rows = []
        try:
            with path.open(encoding="utf-8") as handle:
                for line in handle:
                    if line.strip():
                        rows.append(json.loads(line))
        except (OSError, json.JSONDecodeError):
            return rows
        return rows

    @staticmethod
    def _write_json(path: Path, payload) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="ascii",
        )
        temporary.replace(path)
