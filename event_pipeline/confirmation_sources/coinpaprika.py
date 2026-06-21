from __future__ import annotations

import math

from event_pipeline.confirmation_sources.base import (
    ConfirmationObservation,
    ConfirmationSource,
    JsonHttpClient,
    clamp,
    now_timestamp,
    pair_symbol,
)


class CoinPaprikaSource(ConfirmationSource):
    source_name = "coinpaprika"

    def __init__(
        self,
        base_url: str = "https://api.coinpaprika.com/v1",
        client: JsonHttpClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.client = client or JsonHttpClient()

    def collect(self, pairs: list[str]) -> list[ConfirmationObservation]:
        payload = self.client.request_json("GET", f"{self.base_url}/tickers")
        rows = payload if isinstance(payload, list) else payload.get("data", [])
        by_symbol: dict[str, dict] = {}
        for row in rows:
            symbol = str(row.get("symbol", "")).upper()
            rank = int(row.get("rank") or 10**9)
            current = by_symbol.get(symbol)
            if symbol and (current is None or rank < int(current.get("rank") or 10**9)):
                by_symbol[symbol] = row

        timestamp = now_timestamp()
        observations = []
        for pair in pairs:
            symbol = pair_symbol(pair)
            row = by_symbol.get(symbol)
            if not row:
                continue
            quote = row.get("quotes", {}).get("USD", {})
            percent_change_1h = float(quote.get("percent_change_1h") or 0.0)
            percent_change_24h = float(quote.get("percent_change_24h") or 0.0)
            volume_24h = float(quote.get("volume_24h") or 0.0)
            rank = int(row.get("rank") or 2001)
            momentum = percent_change_24h * 0.7 + percent_change_1h * 0.3
            observations.append(
                ConfirmationObservation(
                    source=self.source_name,
                    pair=pair,
                    timestamp=timestamp,
                    sentiment_score=clamp(momentum / 15.0),
                    news_volume_score=clamp(
                        math.log10(max(volume_24h, 1.0)) / 10.0,
                        0.0,
                        1.0,
                    ),
                    trending_score=clamp(1.0 - (rank - 1) / 2000.0, 0.0, 1.0),
                    risk_score=clamp(
                        max(abs(percent_change_24h) - 12.0, 0.0) / 24.0,
                        0.0,
                        1.0,
                    ),
                    relevance_score=1.0,
                    novelty_score=clamp(abs(percent_change_24h) / 15.0, 0.0, 1.0),
                    source_quality_score=0.75,
                    event_type="coinpaprika_market",
                    external_id=f"coinpaprika:{row.get('id', symbol)}:{timestamp}",
                    metadata={
                        "symbol": symbol,
                        "coinpaprika_id": row.get("id"),
                        "rank": rank,
                        "percent_change_1h": percent_change_1h,
                        "percent_change_24h": percent_change_24h,
                        "volume_24h": volume_24h,
                    },
                )
            )
        return observations
