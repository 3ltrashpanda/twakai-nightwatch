"""
x402 Value-of-Information gate.

Purchases paid data only when the expected information value exceeds the
quoted cost plus a safety margin. Every purchase attempt (approved or rejected)
is recorded.

Decision rule:
    expected_info_value > quoted_cost_usd * (1 + SAFETY_MARGIN)

Expected information value formula:
    EIV = edge_lift_per_unit * notional_at_risk
    edge_lift_per_unit = estimated improvement to route edge from the information

Payee registry: only verified CMC payees are allowed. A wrong payee address
hard-rejects the payment before any spend.
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

# Minimum expected value ratio: EIV must exceed cost by at least this multiplier
SAFETY_MARGIN = 0.25  # EIV must be at least 1.25× the cost

# Verified x402 payee addresses (CMC Agent Hub on Base)
# Update when CMC publishes production payee addresses.
VERIFIED_PAYEES: set[str] = {
    # Placeholder — replace with the actual CMC x402 payee address from
    # https://coinmarketcap.com/api/x402/ when confirmed.
    "0x0000000000000000000000000000000000000001",
}

# Maximum confidence at which additional information is still worth buying.
# Above this threshold the route is already highly confident — no need to pay.
MAX_USEFUL_CONFIDENCE = 0.85

# Minimum uncertainty band below which additional information rarely shifts the decision.
MIN_UNCERTAINTY_FOR_VOI = 0.05


@dataclass
class X402PurchaseRecord:
    purchase_id: str
    decision_id: str
    created_at: int
    provider: str
    endpoint: str
    expected_payee: str
    actual_payee: str
    quoted_cost_usd: float
    approved: bool
    rejection_reason: str = ""
    # Filled in after the purchase completes:
    resource_hash: str = ""
    pre_score: float = 0.0
    post_score: float = 0.0
    changed_decision: bool = False
    settled_at: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


class X402VoiGate:
    """
    Gate that decides whether to buy paid x402 data for a given decision.

    Intended usage:
        gate = X402VoiGate(journal_path)
        if gate.should_buy(decision_id, confidence, notional, edge_est, cost, endpoint, payee):
            gate.record_approved(...)
            # ... call x402 endpoint ...
            gate.record_settled(purchase_id, resource_hash, post_score, changed)
        else:
            gate.record_rejected(decision_id, ...)
    """

    def __init__(self, journal_path: Path) -> None:
        self.journal_path = journal_path
        journal_path.parent.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Core decision
    # ------------------------------------------------------------------

    def expected_info_value(
        self,
        current_confidence: float,
        notional_at_risk: float,
        edge_estimate: float,
    ) -> float:
        """
        Estimate the dollar value of additional information.

        edge_estimate  — fractional improvement to route edge (e.g. 0.05 = 5%)
        notional_at_risk — USD at risk in the potential trade
        """
        if current_confidence >= MAX_USEFUL_CONFIDENCE:
            return 0.0
        uncertainty = 1.0 - current_confidence
        if uncertainty < MIN_UNCERTAINTY_FOR_VOI:
            return 0.0
        # Weight by how much uncertainty remains and the potential edge gain
        eiv = edge_estimate * notional_at_risk * uncertainty
        return round(max(0.0, eiv), 6)

    def should_buy(
        self,
        *,
        current_confidence: float,
        notional_at_risk: float,
        edge_estimate: float,
        quoted_cost_usd: float,
        payee_address: str = "",
        per_call_cap_usd: float = 0.05,
        daily_remaining_usd: float = 0.25,
    ) -> tuple[bool, str]:
        """
        Return (approved, reason).

        reason explains the decision regardless of outcome.
        """
        if quoted_cost_usd <= 0:
            return False, "invalid_cost:must_be_positive"

        if quoted_cost_usd > per_call_cap_usd:
            return False, f"over_per_call_cap:{quoted_cost_usd:.4f}>{per_call_cap_usd:.4f}"

        if quoted_cost_usd > daily_remaining_usd:
            return False, f"over_daily_remaining:{quoted_cost_usd:.4f}>{daily_remaining_usd:.4f}"

        if payee_address and payee_address.lower() not in {p.lower() for p in VERIFIED_PAYEES}:
            return False, f"unverified_payee:{payee_address}"

        eiv = self.expected_info_value(current_confidence, notional_at_risk, edge_estimate)
        threshold = quoted_cost_usd * (1.0 + SAFETY_MARGIN)

        if eiv < threshold:
            return (
                False,
                f"eiv_below_threshold:eiv={eiv:.4f},cost={quoted_cost_usd:.4f}"
                f",threshold={threshold:.4f}",
            )

        return True, f"approved:eiv={eiv:.4f},cost={quoted_cost_usd:.4f}"

    # ------------------------------------------------------------------
    # Journal
    # ------------------------------------------------------------------

    def record_purchase_attempt(
        self,
        *,
        decision_id: str,
        provider: str,
        endpoint: str,
        expected_payee: str,
        actual_payee: str,
        quoted_cost_usd: float,
        approved: bool,
        rejection_reason: str = "",
        pre_score: float = 0.0,
    ) -> X402PurchaseRecord:
        import hashlib, uuid as _uuid
        now = int(time.time())
        purchase_id = hashlib.sha256(
            f"{now}|{decision_id}|{endpoint}|{_uuid.uuid4()}".encode()
        ).hexdigest()[:24]
        record = X402PurchaseRecord(
            purchase_id=purchase_id,
            decision_id=decision_id,
            created_at=now,
            provider=provider,
            endpoint=endpoint,
            expected_payee=expected_payee,
            actual_payee=actual_payee,
            quoted_cost_usd=quoted_cost_usd,
            approved=approved,
            rejection_reason=rejection_reason,
            pre_score=pre_score,
        )
        self._append(record.to_dict())
        return record

    def record_settled(
        self,
        purchase_id: str,
        *,
        resource_hash: str,
        post_score: float,
        changed_decision: bool,
    ) -> None:
        records = self._read_all()
        for rec in records:
            if rec.get("purchase_id") == purchase_id:
                rec["resource_hash"] = resource_hash
                rec["post_score"] = post_score
                rec["changed_decision"] = changed_decision
                rec["settled_at"] = int(time.time())
                break
        self._rewrite(records)

    def today_purchases(self) -> list[dict]:
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).date()
        result = []
        for rec in self._read_all():
            ts = int(rec.get("created_at", 0))
            if datetime.fromtimestamp(ts, timezone.utc).date() == today:
                result.append(rec)
        return result

    def journal(self, *, limit: int = 100) -> list[dict]:
        records = self._read_all()
        return records[-limit:][::-1]

    def summary(self) -> dict:
        all_recs = self._read_all()
        approved = [r for r in all_recs if r.get("approved")]
        changed = [r for r in approved if r.get("changed_decision")]
        total_spent = sum(r.get("quoted_cost_usd", 0.0) for r in approved)
        return {
            "total_attempts": len(all_recs),
            "total_approved": len(approved),
            "total_rejected": len(all_recs) - len(approved),
            "changed_decisions": len(changed),
            "total_spent_usd": round(total_spent, 6),
        }

    def _read_all(self) -> list[dict]:
        try:
            lines = self.journal_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        rows = []
        for line in lines:
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return rows

    def _append(self, record: dict) -> None:
        with self.journal_path.open("a", encoding="ascii") as f:
            f.write(json.dumps(record, separators=(",", ":"), sort_keys=True))
            f.write("\n")

    def _rewrite(self, records: list[dict]) -> None:
        tmp = self.journal_path.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="ascii") as f:
            for rec in records:
                f.write(json.dumps(rec, separators=(",", ":"), sort_keys=True))
                f.write("\n")
        tmp.replace(self.journal_path)
