from __future__ import annotations

import pandas as pd

from event_pipeline.catalog import STRATEGY_EVENT_MAP
from event_pipeline.workers.base import PipelineWorker


class PairEventFingerprintWorker(PipelineWorker):
    def run(self, occurrences: pd.DataFrame) -> pd.DataFrame:
        return self._aggregate(occurrences, ["pair", "timeframe", "event_name"])

    def run_by_regime(self, occurrences: pd.DataFrame) -> pd.DataFrame:
        return self._aggregate(
            occurrences,
            [
                "pair",
                "timeframe",
                "event_name",
                "trend_regime",
                "volatility_regime",
                "volume_regime",
                "cycle_phase",
                "cycle_context",
                "trending_identifier",
                "regression_trend",
                "harmonic_pattern",
                "harmonic_context",
            ],
        )

    def _aggregate(self, occurrences: pd.DataFrame, group_columns: list[str]) -> pd.DataFrame:
        grouped = (
            occurrences.groupby(group_columns)
            .agg(
                occurrences=("event_name", "size"),
                avg_forward_return_3=("forward_return_3", "mean"),
                avg_forward_return_12=("forward_return_12", "mean"),
                avg_forward_return_24=("forward_return_24", "mean"),
                avg_mfe_12=("mfe_12", "mean"),
                avg_mae_12=("mae_12", "mean"),
                avg_strength=("strength", "mean"),
                winrate_12=("forward_return_12", lambda s: float((s > 0).mean())),
                last_timestamp=("timestamp", "max"),
            )
            .reset_index()
        )
        grouped["score"] = (
            grouped["avg_forward_return_12"] * 0.45
            + grouped["avg_forward_return_24"] * 0.35
            + grouped["avg_mfe_12"] * 0.20
            - grouped["avg_mae_12"].abs() * 0.30
        )
        return grouped


class StrategyFingerprintWorker(PipelineWorker):
    def run(self, pair_event_fingerprints: pd.DataFrame) -> pd.DataFrame:
        return self._aggregate(pair_event_fingerprints, ["pair", "timeframe"], include_occurrences=False)

    def run_by_regime(self, regime_event_fingerprints: pd.DataFrame) -> pd.DataFrame:
        return self._aggregate(
            regime_event_fingerprints,
            [
                "pair",
                "timeframe",
                "trend_regime",
                "volatility_regime",
                "volume_regime",
                "cycle_phase",
                "cycle_context",
                "trending_identifier",
                "regression_trend",
                "harmonic_pattern",
                "harmonic_context",
            ],
            include_occurrences=True,
        )

    def _aggregate(
        self,
        pair_event_fingerprints: pd.DataFrame,
        group_columns: list[str],
        include_occurrences: bool,
    ) -> pd.DataFrame:
        rows = []
        for strategy_name, event_names in STRATEGY_EVENT_MAP.items():
            subset = pair_event_fingerprints[pair_event_fingerprints["event_name"].isin(event_names)]
            if subset.empty:
                continue
            aggregations = {
                "supporting_events": ("event_name", "nunique"),
                "weighted_score": ("score", "mean"),
            }
            if include_occurrences:
                aggregations["total_occurrences"] = ("occurrences", "sum")
            aggregated = (
                subset.groupby(group_columns)
                .agg(**aggregations)
                .reset_index()
            )
            aggregated["strategy_name"] = strategy_name
            output_columns = ["strategy_name", *group_columns, "supporting_events", "weighted_score"]
            if include_occurrences:
                output_columns.append("total_occurrences")
            rows.append(aggregated[output_columns])
        if not rows:
            output_columns = ["strategy_name", *group_columns, "supporting_events", "weighted_score"]
            if include_occurrences:
                output_columns.append("total_occurrences")
            return pd.DataFrame(columns=output_columns)
        return pd.concat(rows, ignore_index=True)
