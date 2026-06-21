from __future__ import annotations

import pandas as pd

from event_pipeline.catalog import STRATEGY_EVENT_MAP
from event_pipeline.models import StrategyFingerprint
from event_pipeline.workers.base import PipelineWorker


CONTEXT_COLUMNS = (
    "trend_regime",
    "volatility_regime",
    "volume_regime",
    "cycle_phase",
    "cycle_context",
    "trending_identifier",
    "regression_trend",
    "harmonic_pattern",
    "harmonic_context",
)


class CurrentStrategyMapWorker(PipelineWorker):
    def run(
        self,
        frames: dict[str, pd.DataFrame],
        pair_event_fingerprints: pd.DataFrame,
        timeframe: str,
    ) -> pd.DataFrame:
        rows = []
        for pair, frame in frames.items():
            latest = frame.iloc[-1]
            fingerprint_subset = pair_event_fingerprints[
                (pair_event_fingerprints["pair"] == pair)
                & (pair_event_fingerprints["timeframe"] == timeframe)
            ]
            score_lookup = fingerprint_subset.set_index("event_name")["score"].to_dict()
            for strategy_name, event_names in STRATEGY_EVENT_MAP.items():
                active_events = [name for name in event_names if bool(latest.get(name, False))]
                live_score = sum(score_lookup.get(name, 0.0) for name in active_events)
                fingerprint = StrategyFingerprint(
                    strategy_name=strategy_name,
                    pair=pair,
                    timeframe=timeframe,
                    score=live_score,
                    active_events=len(active_events),
                    supporting_events=sum(1 for name in event_names if name in score_lookup),
                )
                rows.append(
                    {
                        "strategy_name": fingerprint.strategy_name,
                        "pair": fingerprint.pair,
                        "timeframe": fingerprint.timeframe,
                        "active_events": fingerprint.active_events,
                        "supporting_events": fingerprint.supporting_events,
                        "live_score": fingerprint.score,
                    }
                )
        current_map = pd.DataFrame(rows)
        return current_map.sort_values(["pair", "live_score"], ascending=[True, False]).reset_index(drop=True)


class DynamicStrategyRouterWorker(PipelineWorker):
    def __init__(
        self,
        min_occurrences: int = 50,
        min_event_occurrences: int = 10,
        min_context_score: float = 0.0,
        min_price_action_score: float = 0.0,
        min_final_score: float = 0.0,
        min_context_dimensions: int = 4,
    ) -> None:
        self.min_occurrences = min_occurrences
        self.min_event_occurrences = min_event_occurrences
        self.min_context_score = min_context_score
        self.min_price_action_score = min_price_action_score
        self.min_final_score = min_final_score
        self.min_context_dimensions = min_context_dimensions

    def run(
        self,
        frames: dict[str, pd.DataFrame],
        regime_fingerprints: pd.DataFrame,
        regime_event_fingerprints: pd.DataFrame,
        confirmations: pd.DataFrame,
        timeframe: str,
        strategy_policy: dict[str, dict] | None = None,
    ) -> pd.DataFrame:
        strategy_policy = strategy_policy or {}
        confirmation_lookup = confirmations.set_index("pair").to_dict(orient="index") if not confirmations.empty else {}
        rows: list[dict] = []
        for pair, frame in frames.items():
            latest = frame.iloc[-1]
            pair_context = regime_fingerprints[
                (regime_fingerprints["pair"] == pair)
                & (regime_fingerprints["timeframe"] == timeframe)
            ]
            pair_event_context = regime_event_fingerprints[
                (regime_event_fingerprints["pair"] == pair)
                & (regime_event_fingerprints["timeframe"] == timeframe)
            ]
            confirmation = confirmation_lookup.get(pair, {})
            for strategy_name, event_names in STRATEGY_EVENT_MAP.items():
                policy = self._strategy_policy_for(strategy_policy, strategy_name, pair)
                policy_decision = str(policy.get("decision", "unrated"))
                skill_enabled = bool(policy.get("skill_enabled", True))
                policy_profit = float(policy.get("total_profit", 0.0))
                policy_trades = int(float(policy.get("total_trades", 0)))
                strategy_context = pair_context[pair_context["strategy_name"] == strategy_name]
                context = self._select_context(strategy_context, latest)
                active_events = [name for name in event_names if bool(latest.get(name, False))]
                active_event_context = pair_event_context[
                    pair_event_context["event_name"].isin(active_events)
                ]
                matched_events = self._select_active_event_contexts(active_event_context, latest)
                promoted_fingerprints = self._names(policy.get("promote_fingerprints"))
                demoted_fingerprints = self._names(policy.get("demote_fingerprints"))
                disabled_fingerprints = self._names(policy.get("disabled_fingerprints"))
                matched_events = [
                    row for row in matched_events
                    if str(row["event_name"]) not in disabled_fingerprints
                ]
                context_score = float(context["weighted_score"]) if context is not None else 0.0
                occurrences = int(context["total_occurrences"]) if context is not None else 0
                supporting_events = int(context["supporting_events"]) if context is not None else 0
                price_action_score = self._price_action_score(matched_events)
                score_multiplier = float(policy.get("score_multiplier", 1.0))
                fingerprint_adjustment = self._fingerprint_adjustment(
                    matched_events,
                    promoted_fingerprints,
                    demoted_fingerprints,
                )
                price_action_score = price_action_score * score_multiplier + fingerprint_adjustment
                price_action_occurrences = int(
                    sum(int(row["occurrences"]) for row in matched_events)
                )
                matched_event_names = [str(row["event_name"]) for row in matched_events]
                live_event_score = price_action_score
                confirmation_score = self._confirmation_score(confirmation)
                final_score = (
                    context_score * 0.35 + price_action_score * 0.65
                ) * (1.0 + confirmation_score)
                action, reason = self._route_decision(
                    context=context,
                    active_events=active_events,
                    matched_events=matched_events,
                    context_score=context_score,
                    price_action_score=price_action_score,
                    occurrences=occurrences,
                    final_score=final_score,
                    confirmation=confirmation,
                    policy_decision=policy_decision,
                    skill_enabled=skill_enabled,
                    min_final_score=float(policy.get("min_final_score", self.min_final_score)),
                )
                rows.append(
                    {
                        "strategy_name": strategy_name,
                        "pair": pair,
                        "timeframe": timeframe,
                        "route_action": action,
                        "route_reason": reason,
                        "context_score": context_score,
                        "live_event_score": live_event_score,
                        "price_action_score": price_action_score,
                        "confirmation_score": confirmation_score,
                        "final_score": final_score,
                        "context_occurrences": occurrences,
                        "active_events": len(active_events),
                        "active_event_names": ",".join(active_events),
                        "matched_active_events": len(matched_events),
                        "matched_event_names": ",".join(matched_event_names),
                        "price_action_occurrences": price_action_occurrences,
                        "policy_decision": policy_decision,
                        "skill_enabled": skill_enabled,
                        "policy_total_profit": policy_profit,
                        "policy_total_trades": policy_trades,
                        "policy_score_multiplier": score_multiplier,
                        "promoted_fingerprints": ",".join(sorted(promoted_fingerprints)),
                        "demoted_fingerprints": ",".join(sorted(demoted_fingerprints)),
                        "disabled_fingerprints": ",".join(sorted(disabled_fingerprints)),
                        "supporting_events": supporting_events,
                        "cycle_context": str(latest.get("cycle_context", "unknown")),
                        "trending_identifier": str(latest.get("trending_identifier", "unknown")),
                        "regression_trend": str(latest.get("regression_trend", "unknown")),
                        "harmonic_context": str(latest.get("harmonic_context", "unknown")),
                    }
                )
        return pd.DataFrame(rows).sort_values(
            ["pair", "route_action", "final_score"],
            ascending=[True, True, False],
        ).reset_index(drop=True)

    def _select_context(self, fingerprints: pd.DataFrame, latest: pd.Series) -> pd.Series | None:
        if fingerprints.empty:
            return None
        matches = self._matching_context_rows(
            fingerprints,
            latest,
            occurrence_column="total_occurrences",
            min_occurrences=self.min_occurrences,
        )
        if matches.empty:
            return None
        occurrences = int(matches["total_occurrences"].sum())
        weighted_score = self._weighted_average(matches, "weighted_score", "total_occurrences")
        representative = matches.sort_values(
            ["total_occurrences", "weighted_score"],
            ascending=[False, False],
        ).iloc[0].copy()
        representative["total_occurrences"] = occurrences
        representative["weighted_score"] = weighted_score
        representative["supporting_events"] = int(matches["supporting_events"].max())
        return representative

    def _matching_context_rows(
        self,
        fingerprints: pd.DataFrame,
        latest: pd.Series,
        *,
        occurrence_column: str,
        min_occurrences: int,
    ) -> pd.DataFrame:
        match_columns = list(CONTEXT_COLUMNS)
        while len(match_columns) >= self.min_context_dimensions:
            mask = pd.Series(True, index=fingerprints.index)
            for column in match_columns:
                mask &= fingerprints[column] == latest.get(column, "unknown")
            matches = fingerprints[mask]
            if not matches.empty and matches[occurrence_column].sum() >= min_occurrences:
                return matches
            match_columns.pop()
        return fingerprints.iloc[0:0]

    def _select_active_event_contexts(
        self,
        fingerprints: pd.DataFrame,
        latest: pd.Series,
    ) -> list[pd.Series]:
        if fingerprints.empty:
            return []
        selected: list[pd.Series] = []
        for _, event_rows in fingerprints.groupby("event_name"):
            matches = self._matching_context_rows(
                event_rows,
                latest,
                occurrence_column="occurrences",
                min_occurrences=self.min_event_occurrences,
            )
            if matches.empty:
                continue
            representative = matches.sort_values(
                ["occurrences", "score"],
                ascending=[False, False],
            ).iloc[0].copy()
            representative["occurrences"] = int(matches["occurrences"].sum())
            representative["score"] = self._weighted_average(matches, "score", "occurrences")
            selected.append(representative)
        return selected

    def _weighted_average(
        self,
        rows: pd.DataFrame,
        value_column: str,
        weight_column: str,
    ) -> float:
        total_weight = float(rows[weight_column].sum())
        if total_weight <= 0:
            return 0.0
        return float(
            (rows[value_column].astype(float) * rows[weight_column].astype(float)).sum()
            / total_weight
        )

    def _price_action_score(self, matched_events: list[pd.Series]) -> float:
        if not matched_events:
            return 0.0
        total_weight = sum(float(row["occurrences"]) ** 0.5 for row in matched_events)
        if total_weight <= 0:
            return 0.0
        return sum(
            float(row["score"]) * (float(row["occurrences"]) ** 0.5)
            for row in matched_events
        ) / total_weight

    def _strategy_policy_for(
        self,
        strategy_policy: dict[str, dict],
        strategy_name: str,
        pair: str,
    ) -> dict:
        policy = dict(strategy_policy.get(strategy_name, {}))
        pair_overrides = strategy_policy.get("__pair_overrides__", {})
        if isinstance(pair_overrides, dict):
            override = pair_overrides.get(pair, {}).get(strategy_name, {})
            if isinstance(override, dict):
                policy.update(override)
        return policy

    def _fingerprint_adjustment(
        self,
        matched_events: list[pd.Series],
        promoted: set[str],
        demoted: set[str],
    ) -> float:
        if not matched_events:
            return 0.0
        event_names = {str(row["event_name"]) for row in matched_events}
        promoted_hits = len(event_names & promoted)
        demoted_hits = len(event_names & demoted)
        return promoted_hits * 0.05 - demoted_hits * 0.05

    def _names(self, value) -> set[str]:
        if value is None:
            return set()
        if isinstance(value, str):
            return {name.strip() for name in value.split(",") if name.strip()}
        if isinstance(value, (list, tuple, set)):
            return {str(name).strip() for name in value if str(name).strip()}
        return set()

    def _confirmation_score(self, confirmation: dict) -> float:
        if not confirmation:
            return 0.0
        freshness = float(confirmation.get("freshness_score", 0.0))
        sources = min(float(confirmation.get("source_count", 0)) / 3.0, 1.0)
        relevance = float(confirmation.get("relevance_score", 1.0))
        quality = float(confirmation.get("source_quality_score", 1.0))
        novelty = float(confirmation.get("novelty_score", 0.0))
        raw = (
            float(confirmation.get("sentiment_score", 0.0)) * 0.30
            + float(confirmation.get("news_volume_score", 0.0)) * 0.15
            + float(confirmation.get("trending_score", 0.0)) * 0.20
            + novelty * 0.10
            - max(float(confirmation.get("risk_score", 0.0)), 0.0) * 0.50
        )
        return max(min(raw * freshness * sources * relevance * quality, 0.25), -0.50)

    def _route_decision(
        self,
        *,
        context: pd.Series | None,
        active_events: list[str],
        matched_events: list[pd.Series],
        context_score: float,
        price_action_score: float,
        occurrences: int,
        final_score: float,
        confirmation: dict,
        policy_decision: str,
        skill_enabled: bool = True,
        min_final_score: float | None = None,
    ) -> tuple[str, str]:
        min_final_score = self.min_final_score if min_final_score is None else min_final_score
        if not skill_enabled:
            return "suppress", "trading_skill_disabled"
        if not confirmation:
            return "suppress", "missing_or_stale_confirmation"
        if policy_decision in {"discard", "quarantine"}:
            return "suppress", f"strategy_policy_{policy_decision}"
        if context is None:
            return "suppress", "no_context_fingerprint"
        if occurrences < self.min_occurrences:
            return "suppress", "insufficient_context_samples"
        if context_score <= self.min_context_score:
            return "suppress", "nonpositive_context_score"
        if not active_events:
            return "watch", "positive_context_no_active_event"
        if not matched_events:
            return "suppress", "no_active_event_fingerprint"
        if price_action_score <= self.min_price_action_score:
            return "suppress", "nonpositive_price_action_score"
        if float(confirmation.get("risk_score", 0.0)) >= 0.75:
            return "suppress", "external_risk_block"
        if final_score <= min_final_score:
            return "suppress", "confirmation_adjusted_score_too_low"
        return "enable", "positive_context_with_active_event"
