"""
Signal layer: converts router snapshot entries into typed StrategySignal
objects, then aggregates them per stack into a StackSignal or NoTradeDecision.

Design constraints:
- Raw indicator conflicts never directly create trades.
- Conflict is detected before grouping; no-trade is a first-class decision.
- Mean-reversion and breakout strategies on the same pair require explicit
  conflict policy permission to co-execute.
- Every no-trade decision persists its reason codes for audit.
"""
from __future__ import annotations

import hashlib
import time

from event_pipeline.models import (
    NoTradeDecision,
    PairFingerprint,
    StackSignal,
    StrategySignal,
)

MEAN_REVERSION_STRATEGIES = frozenset({
    "EventMeanReversion",
    "EventLevelReclaim",
    "PrimitiveRsiReclaim",
    "PrimitiveVwapBounce",
})
BREAKOUT_STRATEGIES = frozenset({
    "EventRangeBreakout",
    "EventMomentumBreakout",
})
TREND_STRATEGIES = frozenset({
    "EventTrendPullback",
    "PrimitiveEmaBounce",
    "PrimitiveSmaBounce",
})
VOLATILITY_STRATEGIES = frozenset({
    "EventVolatilitySqueeze",
})
MOMENTUM_STRATEGIES = frozenset({
    "EventLiquidityImpulse",
})

ENTRY_TYPE_MAP: dict[str, str] = {
    **{s: "mean-reversion" for s in MEAN_REVERSION_STRATEGIES},
    **{s: "breakout" for s in BREAKOUT_STRATEGIES},
    **{s: "trend-follow" for s in TREND_STRATEGIES},
    **{s: "volatility-expansion" for s in VOLATILITY_STRATEGIES},
    **{s: "momentum" for s in MOMENTUM_STRATEGIES},
}

# Pairs of entry types that conflict unless conflict_policy is "any_confirmed"
CONFLICTING_ENTRY_PAIRS: set[frozenset[str]] = {
    frozenset({"mean-reversion", "breakout"}),
    frozenset({"rejection", "breakout"}),
    frozenset({"volatility-expansion", "mean-reversion"}),
}

_FINGERPRINT_MULTIPLIERS = {
    "promote": 1.2,
    "watch": 1.0,
    "thin": 0.7,
    "suppress": 0.5,
}


class StrategySignalEmitter:
    """
    Converts one route snapshot entry (strategy + pair) into a StrategySignal.
    Accepts pre-loaded data to stay stateless and testable.
    """

    def emit(
        self,
        *,
        strategy: str,
        pair: str,
        timeframe: str,
        route: dict,
        fingerprint: dict | None = None,
        generated_at: int | None = None,
    ) -> StrategySignal:
        if generated_at is None:
            generated_at = int(time.time())
        fingerprint = fingerprint or {}
        route_action = str(route.get("action", "suppress"))
        route_reason = str(route.get("reason", ""))
        price_action_score = float(route.get("price_action_score", 0.0) or 0.0)
        final_score = float(route.get("final_score", 0.0) or 0.0)
        occurrences = int(route.get("price_action_occurrences", 0) or 0)
        matched_events = [
            e for e in str(route.get("matched_event_names", "") or "").split(",") if e
        ]
        indicator_deps = list(dict.fromkeys(matched_events))

        direction = "long" if route_action == "enable" else "avoid"
        entry_type = ENTRY_TYPE_MAP.get(strategy, "unknown")
        confidence = self._confidence(
            price_action_score=price_action_score,
            final_score=final_score,
            occurrences=occurrences,
            fingerprint=fingerprint,
        )
        reason_codes, conflict_tags = self._reason_codes(
            route=route,
            strategy=strategy,
            confidence=confidence,
        )
        signal_id = hashlib.sha256(
            f"{strategy}|{pair}|{timeframe}|{generated_at}".encode()
        ).hexdigest()[:20]

        return StrategySignal(
            strategy_name=strategy,
            pair=pair,
            timeframe=timeframe,
            direction=direction,
            confidence=round(confidence, 6),
            entry_type=entry_type,
            generated_at=generated_at,
            reason_codes=reason_codes,
            conflict_tags=conflict_tags,
            indicator_dependencies=indicator_deps,
            matched_events=matched_events,
            route_action=route_action,
            route_reason=route_reason,
            price_action_score=price_action_score,
            final_score=final_score,
            price_action_occurrences=occurrences,
            fingerprint_reaction_label=str(fingerprint.get("reaction_label", "")),
            fingerprint_rank_score=float(fingerprint.get("rank_score", 0.0) or 0.0),
        )

    def _confidence(
        self,
        *,
        price_action_score: float,
        final_score: float,
        occurrences: int,
        fingerprint: dict,
    ) -> float:
        # Normalize raw scores into 0-1 range (scores can range ~0-5)
        base = min((price_action_score + max(final_score, 0.0)) / 6.0, 1.0)
        fp_label = str(fingerprint.get("reaction_label", ""))
        fp_mult = _FINGERPRINT_MULTIPLIERS.get(fp_label, 0.85)
        if occurrences >= 100:
            sample_mult = 1.0
        elif occurrences >= 50:
            sample_mult = 0.9
        elif occurrences >= 20:
            sample_mult = 0.75
        elif occurrences >= 10:
            sample_mult = 0.55
        else:
            sample_mult = 0.35
        return min(base * fp_mult * sample_mult, 1.0)

    def _reason_codes(
        self,
        *,
        route: dict,
        strategy: str,
        confidence: float,
    ) -> tuple[list[str], list[str]]:
        reasons: list[str] = []
        conflicts: list[str] = []
        policy = str(route.get("policy_decision", "unrated"))
        if policy in {"quarantine", "discard"}:
            reasons.append(f"policy_{policy}")
            conflicts.append(f"policy_{policy}")
        if route.get("action", "suppress") != "enable":
            reasons.append("route_suppressed")
        if float(route.get("price_action_score", 0.0) or 0.0) <= 0:
            reasons.append("nonpositive_price_action_score")
        if int(route.get("price_action_occurrences", 0) or 0) < 10:
            reasons.append("insufficient_occurrences")
        if not route.get("matched_event_names"):
            reasons.append("no_matched_events")
        if confidence < 0.30:
            reasons.append("confidence_below_minimum")
        entry_type = ENTRY_TYPE_MAP.get(strategy, "unknown")
        if entry_type == "unknown":
            conflicts.append("unknown_entry_type")
        return reasons, conflicts


class StackSignalAggregator:
    """
    Aggregates StrategySignal objects for a stack into StackSignal or
    NoTradeDecision by applying the stack's conflict_policy.

    Conflict policies:
    - consensus: ≥ 2 eligible votes AND ≥ 50% of total votes eligible.
    - ranked: any eligible vote with max confidence above threshold.
    - any_confirmed: any single eligible vote (most permissive).
    """

    MIN_CONFIDENCE_DEFAULT = 0.40

    def aggregate(
        self,
        signals: list[StrategySignal],
        *,
        stack: dict,
        pair: str,
        timeframe: str,
        min_confidence: float | None = None,
    ) -> StackSignal | NoTradeDecision:
        stack_id = str(stack.get("stack_id", "unknown"))
        stack_name = str(stack.get("name", stack_id))
        conflict_policy = str(stack.get("conflict_policy", "consensus"))
        if min_confidence is None:
            min_confidence = float(
                stack.get("risk_settings", {}).get(
                    "min_confidence", self.MIN_CONFIDENCE_DEFAULT
                )
            )
        now = int(time.time())

        eligible = [s for s in signals if self._is_eligible(s, min_confidence)]
        conflicts = self._detect_conflicts(signals, eligible, conflict_policy)
        conflict_score = len(conflicts) / max(len(signals), 1)

        no_trade_reasons = self._no_trade_reasons(
            signals=signals,
            eligible=eligible,
            conflicts=conflicts,
            conflict_score=conflict_score,
            conflict_policy=conflict_policy,
            min_confidence=min_confidence,
        )

        if no_trade_reasons:
            return NoTradeDecision(
                stack_id=stack_id,
                pair=pair,
                timeframe=timeframe,
                reasons=no_trade_reasons,
                conflict_score=round(conflict_score, 4),
                confidence=round(max((s.confidence for s in eligible), default=0.0), 4),
                generated_at=now,
                source_signals=list(signals),
            )

        best = max(eligible, key=lambda s: s.confidence)
        avg_confidence = sum(s.confidence for s in eligible) / len(eligible)
        return StackSignal(
            stack_id=stack_id,
            stack_name=stack_name,
            pair=pair,
            timeframe=timeframe,
            action="enter",
            direction=best.direction,
            confidence=round(avg_confidence, 4),
            conflict_policy=conflict_policy,
            participating_strategies=[s.strategy_name for s in signals],
            eligible_signals=[s.strategy_name for s in eligible],
            conflicts=conflicts,
            reason_codes=list({r for s in eligible for r in s.reason_codes}),
            best_entry=best.proposed_entry,
            stop_price=best.stop_price,
            take_profit_price=best.take_profit_price,
            expected_r_multiple=best.expected_r_multiple,
            generated_at=now,
            source_signals=list(signals),
        )

    def _is_eligible(self, signal: StrategySignal, min_confidence: float) -> bool:
        if signal.direction not in {"long", "short"}:
            return False
        if signal.confidence < min_confidence:
            return False
        if signal.route_action != "enable":
            return False
        if any(tag.startswith("policy_quarantine") or tag.startswith("policy_discard")
               for tag in signal.conflict_tags):
            return False
        return True

    def _detect_conflicts(
        self,
        all_signals: list[StrategySignal],
        eligible: list[StrategySignal],
        conflict_policy: str,
    ) -> list[str]:
        if conflict_policy == "any_confirmed":
            return []
        conflicts: list[str] = []
        entry_types = {s.entry_type for s in eligible}
        for pair_set in CONFLICTING_ENTRY_PAIRS:
            if pair_set.issubset(entry_types):
                conflict_label = "_vs_".join(sorted(pair_set))
                conflicts.append(f"entry_type_conflict:{conflict_label}")
        directions = {s.direction for s in eligible if s.direction in {"long", "short"}}
        if len(directions) > 1:
            conflicts.append("direction_conflict:long_vs_short")
        return sorted(set(conflicts))

    def _no_trade_reasons(
        self,
        *,
        signals: list[StrategySignal],
        eligible: list[StrategySignal],
        conflicts: list[str],
        conflict_score: float,
        conflict_policy: str,
        min_confidence: float,
    ) -> list[str]:
        reasons: list[str] = []
        if not signals:
            reasons.append("no_signals")
            return reasons
        if not eligible:
            reasons.append("no_eligible_signals")
            reasons.extend(list({r for s in signals for r in s.reason_codes})[:5])
            return reasons
        max_conf = max(s.confidence for s in eligible)
        if max_conf < min_confidence:
            reasons.append(f"confidence_below_threshold:{min_confidence:.2f}")
        if conflict_policy == "consensus":
            if len(eligible) < 2:
                reasons.append("consensus_requires_min_2_eligible")
            if len(signals) > 1 and len(eligible) < max(1, len(signals) // 2):
                reasons.append("consensus_below_50pct")
        if conflict_policy == "ranked" and max_conf <= 0:
            reasons.append("ranked_no_positive_confidence")
        if conflicts and conflict_policy != "any_confirmed":
            reasons.extend(conflicts)
        return reasons


def build_pair_fingerprint_from_route(
    pair: str,
    timeframe: str,
    route_snapshot: dict,
    fingerprint_lookup: dict | None = None,
) -> PairFingerprint:
    """
    Constructs a PairFingerprint from a route snapshot and optional fingerprint
    lookup row. Used by the scanner to maintain live pair state.
    """
    routes = route_snapshot.get("routes", {})
    pair_routes = routes.get(pair, {}) if isinstance(routes, dict) else {}
    fingerprint_lookup = fingerprint_lookup or {}

    all_events: list[str] = []
    scores: list[float] = []
    for strategy_route in pair_routes.values():
        if not isinstance(strategy_route, dict):
            continue
        events = str(strategy_route.get("active_event_names", "") or "").split(",")
        all_events.extend(e for e in events if e)
        s = float(strategy_route.get("price_action_score", 0.0) or 0.0)
        if s > 0:
            scores.append(s)

    trend_state = "neutral"
    range_state = "ranging"
    if any("bull" in e or "breakout" in e or "bos" in e for e in all_events):
        trend_state = "uptrend"
        range_state = "breakout"
    elif any("bear" in e or "breakdown" in e for e in all_events):
        trend_state = "downtrend"
        range_state = "breakdown"
    elif any("squeeze" in e or "compression" in e for e in all_events):
        range_state = "ranging"

    strategy_perf: dict[str, dict] = {}
    if fingerprint_lookup:
        for strategy, fp in fingerprint_lookup.items():
            if isinstance(fp, dict) and fp.get("avg_winrate_12") is not None:
                strategy_perf[strategy] = {
                    "win_rate": float(fp.get("avg_winrate_12", 0.0) or 0.0),
                    "rank_score": float(fp.get("rank_score", 0.0) or 0.0),
                    "occurrences": int(fp.get("total_occurrences", 0) or 0),
                }

    return PairFingerprint(
        pair=pair,
        timeframe=timeframe,
        trend_state=trend_state,
        range_state=range_state,
        strategy_historical_performance=strategy_perf,
        last_updated=int(time.time()),
    )
