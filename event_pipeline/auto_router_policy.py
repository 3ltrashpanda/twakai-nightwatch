from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import uuid


@dataclass(frozen=True)
class RouterPolicyProposal:
    pair: str
    strategy: str
    decision: str
    score_multiplier: float
    promote_fingerprints: list[str]
    demote_fingerprints: list[str]
    reason: str
    evidence: dict

    def to_dict(self) -> dict:
        return {
            "pair": self.pair,
            "strategy": self.strategy,
            "decision": self.decision,
            "score_multiplier": self.score_multiplier,
            "promote_fingerprints": self.promote_fingerprints,
            "demote_fingerprints": self.demote_fingerprints,
            "reason": self.reason,
            "evidence": self.evidence,
        }


class AutoRouterPolicyAgent:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.agent_dir = root / "user_data" / "agent"
        self.memory_dir = self.agent_dir / "router_policy_memory"
        self.proposal_path = self.agent_dir / "router_policy_proposals.json"
        self.paper_positions_path = self.agent_dir / "paper_positions.json"
        self.strategy_policy_path = root / "user_data" / "signals" / "strategy_policy.json"
        self.route_snapshot_path = root / "user_data" / "signals" / "router" / "route_snapshot.json"
        self.confirmations_path = root / "user_data" / "signals" / "confirmations.jsonl"
        self.memory_dir.mkdir(parents=True, exist_ok=True)

    def run(
        self,
        *,
        apply: bool = False,
        min_closed_samples: int = 3,
        promote_win_rate: float = 0.60,
        demote_win_rate: float = 0.35,
    ) -> dict:
        memory_rows = self._build_memory_rows()
        self._append_memory(memory_rows)
        proposals = self._proposals(
            memory_rows,
            min_closed_samples=min_closed_samples,
            promote_win_rate=promote_win_rate,
            demote_win_rate=demote_win_rate,
        )
        payload = {
            "generated_at": int(time.time()),
            "applied": bool(apply),
            "memory_rows": len(memory_rows),
            "proposal_count": len(proposals),
            "proposals": [proposal.to_dict() for proposal in proposals],
        }
        self.proposal_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="ascii",
        )
        if apply and proposals:
            self._apply(proposals)
        return payload

    def _build_memory_rows(self) -> list[dict]:
        route_snapshot = self._read_json(self.route_snapshot_path)
        confirmations = self._latest_confirmations()
        positions = self._read_json(self.paper_positions_path)
        rows: list[dict] = []
        if not isinstance(positions, list):
            return rows
        for position in positions:
            if position.get("status") == "open":
                continue
            pair = str(position.get("pair", ""))
            strategy = str(position.get("strategy", ""))
            route = route_snapshot.get("routes", {}).get(pair, {}).get(strategy, {})
            confirmation = confirmations.get(pair, {})
            pnl = float(position.get("realized_pnl_usd", 0.0) or 0.0)
            rows.append(
                {
                    "memory_id": uuid.uuid4().hex[:16],
                    "timestamp": int(time.time()),
                    "pair": pair,
                    "strategy": strategy,
                    "fingerprint": str(position.get("fingerprint", "")),
                    "win": pnl > 0,
                    "realized_pnl_usd": pnl,
                    "entry_price": float(position.get("entry_price", 0.0) or 0.0),
                    "mark_price": float(position.get("mark_price", 0.0) or 0.0),
                    "conviction": float(position.get("conviction", 0.0) or 0.0),
                    "route_action": route.get("action"),
                    "route_reason": route.get("reason"),
                    "matched_event_names": route.get("matched_event_names", []),
                    "active_event_names": route.get("active_event_names", []),
                    "final_score": float(route.get("final_score", 0.0) or 0.0),
                    "price_action_score": float(route.get("price_action_score", 0.0) or 0.0),
                    "confirmation_score": float(route.get("confirmation_score", 0.0) or 0.0),
                    "confirmation": {
                        "source_count": confirmation.get("source_count"),
                        "risk_score": confirmation.get("risk_score"),
                        "sentiment_score": confirmation.get("sentiment_score"),
                        "trending_score": confirmation.get("trending_score"),
                        "timestamp": confirmation.get("timestamp"),
                    },
                }
            )
        return rows

    def _proposals(
        self,
        rows: list[dict],
        *,
        min_closed_samples: int,
        promote_win_rate: float,
        demote_win_rate: float,
    ) -> list[RouterPolicyProposal]:
        grouped: dict[tuple[str, str], list[dict]] = {}
        for row in rows:
            grouped.setdefault((row["pair"], row["strategy"]), []).append(row)
        proposals: list[RouterPolicyProposal] = []
        for (pair, strategy), group in sorted(grouped.items()):
            if len(group) < min_closed_samples:
                continue
            wins = [row for row in group if row["win"]]
            losses = [row for row in group if not row["win"]]
            win_rate = len(wins) / len(group)
            pnl = sum(float(row["realized_pnl_usd"]) for row in group)
            promote = self._top_fingerprints(wins)
            demote = self._top_fingerprints(losses)
            if win_rate >= promote_win_rate and pnl > 0:
                proposals.append(
                    RouterPolicyProposal(
                        pair=pair,
                        strategy=strategy,
                        decision="promote",
                        score_multiplier=1.15,
                        promote_fingerprints=promote,
                        demote_fingerprints=demote[:1],
                        reason="paper_memory_positive_win_rate_and_pnl",
                        evidence={"samples": len(group), "win_rate": win_rate, "pnl": pnl},
                    )
                )
            elif win_rate <= demote_win_rate or pnl < 0:
                proposals.append(
                    RouterPolicyProposal(
                        pair=pair,
                        strategy=strategy,
                        decision="quarantine",
                        score_multiplier=0.75,
                        promote_fingerprints=promote[:1],
                        demote_fingerprints=demote,
                        reason="paper_memory_low_win_rate_or_negative_pnl",
                        evidence={"samples": len(group), "win_rate": win_rate, "pnl": pnl},
                    )
                )
        return proposals

    def _apply(self, proposals: list[RouterPolicyProposal]) -> None:
        policy = self._read_json(self.strategy_policy_path)
        policy.setdefault("policy_version", 1)
        policy.setdefault("strategies", {})
        pair_overrides = policy.setdefault("pair_overrides", {})
        for proposal in proposals:
            pair_overrides.setdefault(proposal.pair, {})[proposal.strategy] = {
                "decision": proposal.decision,
                "score_multiplier": proposal.score_multiplier,
                "promote_fingerprints": proposal.promote_fingerprints,
                "demote_fingerprints": proposal.demote_fingerprints,
                "notes": proposal.reason,
                "updated_at": int(time.time()),
                "updated_by": "auto_router_policy_agent",
            }
        policy["updated_at"] = int(time.time())
        policy["updated_by"] = "auto_router_policy_agent"
        self.strategy_policy_path.write_text(
            json.dumps(policy, indent=2, sort_keys=True) + "\n",
            encoding="ascii",
        )

    def _append_memory(self, rows: list[dict]) -> None:
        if not rows:
            return
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        path = self.memory_dir / f"{day}.jsonl"
        with path.open("a", encoding="ascii") as handle:
            for row in rows:
                handle.write(json.dumps(row, separators=(",", ":"), sort_keys=True))
                handle.write("\n")

    def _latest_confirmations(self) -> dict[str, dict]:
        latest: dict[str, dict] = {}
        try:
            lines = self.confirmations_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return latest
        for line in lines:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            pair = str(row.get("pair", ""))
            if not pair:
                continue
            if int(row.get("timestamp", 0) or 0) >= int(latest.get(pair, {}).get("timestamp", 0) or 0):
                latest[pair] = row
        return latest

    @staticmethod
    def _top_fingerprints(rows: list[dict]) -> list[str]:
        counts: dict[str, int] = {}
        for row in rows:
            names = []
            names.extend(row.get("matched_event_names") or [])
            if row.get("fingerprint"):
                names.append(str(row["fingerprint"]))
            for name in names:
                counts[name] = counts.get(name, 0) + 1
        return [
            name for name, _count in sorted(
                counts.items(),
                key=lambda item: (-item[1], item[0]),
            )[:5]
        ]

    @staticmethod
    def _read_json(path: Path):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
