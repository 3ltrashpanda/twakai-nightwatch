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


class CoinGeckoSource(ConfirmationSource):
    source_name = "coingecko"

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.coingecko.com/api/v3",
        api_key_header: str = "x-cg-demo-api-key",
        client: JsonHttpClient | None = None,
        market_limit: int = 250,
        trending_enabled: bool = True,
    ) -> None:
        if not api_key:
            raise ValueError("CoinGecko requires an API key")
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.api_key_header = api_key_header
        self.client = client or JsonHttpClient()
        self.market_limit = market_limit
        self.trending_enabled = trending_enabled
        self.collection_failures: list[dict[str, str]] = []

    def collect(self, pairs: list[str]) -> list[ConfirmationObservation]:
        self.collection_failures = []
        markets = self._get(
            "/coins/markets",
            {
                "vs_currency": "usd",
                "order": "market_cap_desc",
                "per_page": self.market_limit,
                "page": 1,
                "sparkline": "false",
                "price_change_percentage": "1h,24h",
            },
        )
        by_symbol: dict[str, dict] = {}
        for row in markets if isinstance(markets, list) else []:
            symbol = str(row.get("symbol", "")).upper()
            rank = int(row.get("market_cap_rank") or 10**9)
            current = by_symbol.get(symbol)
            if symbol and (
                current is None
                or rank < int(current.get("market_cap_rank") or 10**9)
            ):
                by_symbol[symbol] = row
        trending_ranks = self._trending_ranks() if self.trending_enabled else {}

        timestamp = now_timestamp()
        observations: list[ConfirmationObservation] = []
        for pair in pairs:
            symbol = pair_symbol(pair)
            row = by_symbol.get(symbol)
            if row:
                observations.append(self._market_observation(pair, symbol, row, timestamp))
            trending_rank = trending_ranks.get(symbol)
            if trending_rank is not None:
                observations.append(
                    ConfirmationObservation(
                        source=self.source_name,
                        pair=pair,
                        timestamp=timestamp,
                        trending_score=clamp(
                            1.0 - trending_rank / max(len(trending_ranks), 1),
                            0.0,
                            1.0,
                        ),
                        relevance_score=1.0,
                        source_quality_score=0.85,
                        event_type="coingecko_trending",
                        external_id=f"coingecko_trending:{symbol}:{timestamp}",
                        metadata={"symbol": symbol, "trending_rank": trending_rank + 1},
                    )
                )
        return observations

    def _market_observation(
        self,
        pair: str,
        symbol: str,
        row: dict,
        timestamp: int,
    ) -> ConfirmationObservation:
        percent_change_1h = float(
            row.get("price_change_percentage_1h_in_currency") or 0.0
        )
        percent_change_24h = float(row.get("price_change_percentage_24h") or 0.0)
        volume_24h = float(row.get("total_volume") or 0.0)
        rank = int(row.get("market_cap_rank") or self.market_limit + 1)
        momentum = percent_change_24h * 0.7 + percent_change_1h * 0.3
        return ConfirmationObservation(
            source=self.source_name,
            pair=pair,
            timestamp=timestamp,
            sentiment_score=clamp(momentum / 15.0),
            news_volume_score=clamp(
                math.log10(max(volume_24h, 1.0)) / 10.0,
                0.0,
                1.0,
            ),
            trending_score=clamp(
                1.0 - (rank - 1) / max(self.market_limit, 1),
                0.0,
                1.0,
            ),
            risk_score=clamp(
                max(abs(percent_change_24h) - 12.0, 0.0) / 24.0,
                0.0,
                1.0,
            ),
            relevance_score=1.0,
            novelty_score=clamp(abs(percent_change_24h) / 15.0, 0.0, 1.0),
            source_quality_score=0.85,
            event_type="coingecko_market",
            external_id=f"coingecko:{row.get('id', symbol)}:{timestamp}",
            metadata={
                "symbol": symbol,
                "coingecko_id": row.get("id"),
                "market_cap_rank": rank,
                "percent_change_1h": percent_change_1h,
                "percent_change_24h": percent_change_24h,
                "volume_24h": volume_24h,
            },
        )

    def _trending_ranks(self) -> dict[str, int]:
        try:
            payload = self._get("/search/trending", {})
        except Exception as exc:
            self.collection_failures.append({"error": f"search_trending: {exc}"})
            return {}
        coins = payload.get("coins", []) if isinstance(payload, dict) else []
        return {
            str(row.get("item", {}).get("symbol", "")).upper(): index
            for index, row in enumerate(coins)
            if row.get("item", {}).get("symbol")
        }

    def _get(self, path: str, params: dict):
        return self.client.request_json(
            "GET",
            f"{self.base_url}{path}",
            params=params,
            headers={self.api_key_header: self.api_key},
        )
