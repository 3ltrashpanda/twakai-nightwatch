from __future__ import annotations

import math

from event_pipeline.confirmation_sources.base import (
    ConfirmationObservation,
    ConfirmationSource,
    JsonHttpClient,
    clamp,
    now_timestamp,
)


class BinanceUsSource(ConfirmationSource):
    source_name = "binance_us"

    def __init__(
        self,
        base_url: str = "https://api.binance.us",
        client: JsonHttpClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.client = client or JsonHttpClient()

    def collect(self, pairs: list[str]) -> list[ConfirmationObservation]:
        observations = []
        for pair in pairs:
            symbol = pair.replace("/", "")
            depth = self._get("/api/v3/depth", {"symbol": symbol, "limit": 20})
            ticker = self._get("/api/v3/ticker/24hr", {"symbol": symbol})
            imbalance = self._book_imbalance(depth)
            price_change = float(ticker.get("priceChangePercent", 0.0)) / 100.0
            quote_volume = float(ticker.get("quoteVolume", 0.0))
            volume_score = clamp(math.log10(max(quote_volume, 1.0)) / 9.0, 0.0, 1.0)
            spread_risk = self._spread_risk(depth)
            observations.append(
                ConfirmationObservation(
                    source=self.source_name,
                    pair=pair,
                    timestamp=now_timestamp(),
                    sentiment_score=clamp(imbalance * 0.6 + price_change / 0.10 * 0.4),
                    trending_score=volume_score,
                    risk_score=spread_risk,
                    relevance_score=1.0,
                    novelty_score=clamp(abs(price_change) / 0.10, 0.0, 1.0),
                    source_quality_score=0.9,
                    event_type="spot_market_structure",
                    external_id=f"{symbol}:{ticker.get('closeTime', now_timestamp())}",
                    metadata={
                        "price_change_24h": price_change,
                        "quote_volume_24h": quote_volume,
                        "orderbook_imbalance": imbalance,
                    },
                )
            )
        return observations

    def _get(self, path: str, params: dict):
        return self.client.request_json("GET", f"{self.base_url}{path}", params=params)

    @staticmethod
    def _book_imbalance(depth: dict) -> float:
        bids = sum(float(price) * float(size) for price, size in depth.get("bids", []))
        asks = sum(float(price) * float(size) for price, size in depth.get("asks", []))
        total = bids + asks
        return (bids - asks) / total if total else 0.0

    @staticmethod
    def _spread_risk(depth: dict) -> float:
        bids = depth.get("bids", [])
        asks = depth.get("asks", [])
        if not bids or not asks:
            return 1.0
        bid = float(bids[0][0])
        ask = float(asks[0][0])
        midpoint = (bid + ask) / 2.0
        spread = (ask - bid) / midpoint if midpoint else 1.0
        return clamp(spread / 0.01, 0.0, 1.0)
