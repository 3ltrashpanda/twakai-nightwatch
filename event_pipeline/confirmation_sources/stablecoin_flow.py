from __future__ import annotations

from event_pipeline.confirmation_sources.base import (
    ConfirmationObservation,
    ConfirmationSource,
    JsonHttpClient,
    clamp,
    now_timestamp,
)


class StablecoinFlowSource(ConfirmationSource):
    source_name = "stablecoin_flow"

    def __init__(
        self,
        endpoint: str = "https://stablecoins.llama.fi/stablecoincharts/all",
        client: JsonHttpClient | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.client = client or JsonHttpClient()

    def collect(self, pairs: list[str]) -> list[ConfirmationObservation]:
        payload = self.client.request_json("GET", self.endpoint)
        rows = payload if isinstance(payload, list) else payload.get("data", [])
        supplies = [
            (int(row.get("date", 0)), self._supply(row.get("totalCirculatingUSD", 0.0)))
            for row in rows
        ]
        supplies = [(timestamp, supply) for timestamp, supply in supplies if supply > 0]
        if len(supplies) < 8:
            return []
        latest = supplies[-1][1]
        change_1d = latest / supplies[-2][1] - 1.0
        change_7d = latest / supplies[-8][1] - 1.0
        sentiment = clamp(change_1d / 0.005 * 0.4 + change_7d / 0.02 * 0.6)
        contraction_risk = clamp(-change_7d / 0.02, 0.0, 1.0)
        return [
            ConfirmationObservation(
                source=self.source_name,
                pair=pair,
                timestamp=now_timestamp(),
                sentiment_score=sentiment,
                trending_score=clamp(abs(change_7d) / 0.02, 0.0, 1.0),
                risk_score=contraction_risk,
                relevance_score=0.8,
                novelty_score=clamp(abs(change_1d) / 0.005, 0.0, 1.0),
                source_quality_score=0.85,
                event_type="stablecoin_liquidity",
                external_id=f"stablecoins:{supplies[-1][0]}",
                metadata={"change_1d": change_1d, "change_7d": change_7d},
            )
            for pair in pairs
        ]

    @staticmethod
    def _supply(value) -> float:
        if isinstance(value, dict):
            value = value.get("peggedUSD", sum(float(item or 0.0) for item in value.values()))
        return float(value or 0.0)
