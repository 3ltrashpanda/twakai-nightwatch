from __future__ import annotations

from collections import defaultdict
import math
import time

from event_pipeline.confirmation_sources.base import ConfirmationObservation, clamp


class ConfirmationAggregator:
    def __init__(self, max_age_seconds: int = 6 * 60 * 60) -> None:
        self.max_age_seconds = max_age_seconds

    def aggregate(
        self,
        observations: list[ConfirmationObservation],
        as_of_timestamp: int | None = None,
    ) -> list[dict]:
        grouped: dict[str, list[ConfirmationObservation]] = defaultdict(list)
        seen: set[tuple[str, str, str]] = set()
        for observation in observations:
            dedupe_key = (observation.source, observation.pair, observation.external_id)
            if observation.external_id and dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            grouped[observation.pair].append(observation)

        return [
            self._aggregate_pair(pair, rows, as_of_timestamp)
            for pair, rows in sorted(grouped.items())
        ]

    def _aggregate_pair(
        self,
        pair: str,
        rows: list[ConfirmationObservation],
        as_of_timestamp: int | None,
    ) -> dict:
        now = int(as_of_timestamp if as_of_timestamp is not None else time.time())
        weights = []
        for row in rows:
            age = max(now - row.timestamp, 0)
            freshness = math.exp(-age / max(self.max_age_seconds, 1))
            weights.append(
                freshness
                * clamp(row.relevance_score, 0.0, 1.0)
                * clamp(row.source_quality_score, 0.0, 1.0)
            )
        weight_sum = sum(weights)

        def weighted(field: str) -> float:
            if weight_sum <= 0:
                return 0.0
            return clamp(
                sum(float(getattr(row, field)) * weight for row, weight in zip(rows, weights))
                / weight_sum
            )

        return {
            "pair": pair,
            "timestamp": max(row.timestamp for row in rows),
            "sentiment_score": weighted("sentiment_score"),
            "news_volume_score": weighted("news_volume_score"),
            "trending_score": weighted("trending_score"),
            "risk_score": max(clamp(row.risk_score, 0.0, 1.0) for row in rows),
            "source_count": len({row.source for row in rows}),
            "relevance_score": sum(row.relevance_score for row in rows) / len(rows),
            "novelty_score": weighted("novelty_score"),
            "source_quality_score": sum(row.source_quality_score for row in rows) / len(rows),
        }
