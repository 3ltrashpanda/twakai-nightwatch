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


class CoinMarketCapSource(ConfirmationSource):
    source_name = "coinmarketcap"

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://pro-api.coinmarketcap.com",
        client: JsonHttpClient | None = None,
        listing_limit: int = 200,
        trending_limit: int = 100,
        trending_enabled: bool = True,
    ) -> None:
        if not api_key:
            raise ValueError("CoinMarketCap requires an API key")
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.client = client or JsonHttpClient()
        self.listing_limit = listing_limit
        self.trending_limit = trending_limit
        self.trending_enabled = trending_enabled
        self.collection_failures: list[dict[str, str]] = []

    def collect(self, pairs: list[str]) -> list[ConfirmationObservation]:
        self.collection_failures = []
        listings = self._get(
            "/v1/cryptocurrency/listings/latest",
            {
                "start": 1,
                "limit": self.listing_limit,
                "convert": "USD",
                "sort": "market_cap",
            },
        )
        listing_rows = {
            str(row.get("symbol", "")).upper(): row
            for row in self._rows(listings)
        }
        trending_ranks = self._trending_ranks() if self.trending_enabled else {}
        timestamp = now_timestamp()
        observations: list[ConfirmationObservation] = []
        for pair in pairs:
            symbol = pair_symbol(pair)
            row = listing_rows.get(symbol)
            if row:
                observations.append(self._listing_observation(pair, symbol, row, timestamp))
            rank = trending_ranks.get(symbol)
            if rank is not None:
                observations.append(
                    ConfirmationObservation(
                        source=self.source_name,
                        pair=pair,
                        timestamp=timestamp,
                        trending_score=clamp(1.0 - rank / max(self.trending_limit, 1), 0.0, 1.0),
                        relevance_score=1.0,
                        source_quality_score=0.95,
                        event_type="cmc_trending",
                        external_id=f"cmc_trending:{symbol}:{timestamp}",
                        metadata={"symbol": symbol, "trending_rank": rank + 1},
                    )
                )
        return observations

    def _listing_observation(
        self,
        pair: str,
        symbol: str,
        row: dict,
        timestamp: int,
    ) -> ConfirmationObservation:
        quote = row.get("quote", {}).get("USD", {})
        percent_change_1h = float(quote.get("percent_change_1h") or 0.0)
        percent_change_24h = float(quote.get("percent_change_24h") or 0.0)
        volume_24h = float(quote.get("volume_24h") or 0.0)
        volume_change_24h = float(quote.get("volume_change_24h") or 0.0)
        cmc_rank = int(row.get("cmc_rank") or self.listing_limit + 1)
        momentum = percent_change_24h * 0.7 + percent_change_1h * 0.3
        volume_score = clamp(math.log10(max(volume_24h, 1.0)) / 10.0, 0.0, 1.0)
        trend_score = clamp(
            (1.0 - (cmc_rank - 1) / max(self.listing_limit, 1)) * 0.6
            + clamp(volume_change_24h / 100.0, -1.0, 1.0) * 0.4,
            -1.0,
            1.0,
        )
        risk_score = clamp(max(abs(percent_change_24h) - 12.0, 0.0) / 24.0, 0.0, 1.0)
        return ConfirmationObservation(
            source=self.source_name,
            pair=pair,
            timestamp=timestamp,
            sentiment_score=clamp(momentum / 15.0),
            news_volume_score=volume_score,
            trending_score=trend_score,
            risk_score=risk_score,
            relevance_score=1.0,
            novelty_score=clamp(abs(percent_change_24h) / 15.0, 0.0, 1.0),
            source_quality_score=0.95,
            event_type="cmc_market",
            external_id=f"cmc_listing:{symbol}:{row.get('id', symbol)}:{timestamp}",
            metadata={
                "symbol": symbol,
                "cmc_id": row.get("id"),
                "cmc_rank": cmc_rank,
                "percent_change_1h": percent_change_1h,
                "percent_change_24h": percent_change_24h,
                "volume_24h": volume_24h,
                "volume_change_24h": volume_change_24h,
            },
        )

    def _trending_ranks(self) -> dict[str, int]:
        try:
            payload = self._get(
                "/v1/cryptocurrency/trending/latest",
                {"limit": self.trending_limit},
            )
        except Exception as exc:
            self.collection_failures.append({"error": f"trending_latest: {exc}"})
            return {}
        return {
            str(row.get("symbol", "")).upper(): index
            for index, row in enumerate(self._rows(payload))
            if row.get("symbol")
        }

    def _get(self, path: str, params: dict):
        return self.client.request_json(
            "GET",
            f"{self.base_url}{path}",
            params=params,
            headers={"X-CMC_PRO_API_KEY": self.api_key},
        )

    @staticmethod
    def _rows(payload) -> list[dict]:
        data = payload.get("data", []) if isinstance(payload, dict) else []
        if isinstance(data, dict):
            return list(data.values())
        return data if isinstance(data, list) else []
