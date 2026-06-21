from __future__ import annotations

from datetime import datetime, timezone

from event_pipeline.confirmation_sources.base import (
    ConfirmationObservation,
    ConfirmationSource,
    JsonHttpClient,
    clamp,
    now_timestamp,
    pair_symbol,
)


NEGATIVE_CATEGORIES = {"token unlock", "delisting", "lawsuit", "hack", "exploit"}
POSITIVE_CATEGORIES = {"listing", "mainnet", "hard fork", "partnership", "release", "upgrade"}


class CoinMarketCalSource(ConfirmationSource):
    source_name = "coinmarketcal"

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://developers.coinmarketcal.com/v1",
        days_ahead: int = 14,
        client: JsonHttpClient | None = None,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.days_ahead = days_ahead
        self.client = client or JsonHttpClient()

    def collect(self, pairs: list[str]) -> list[ConfirmationObservation]:
        payload = self.client.request_json(
            "GET",
            f"{self.base_url}/events",
            params={"max": 300, "sortBy": "created_desc"},
            headers={"x-api-key": self.api_key},
        )
        events = payload.get("body", payload.get("events", payload if isinstance(payload, list) else []))
        observations = []
        for event in events:
            symbols = self._symbols(event)
            categories = self._categories(event)
            event_timestamp = self._event_timestamp(event)
            if event_timestamp and event_timestamp > now_timestamp() + self.days_ahead * 86400:
                continue
            sentiment, risk = self._direction(categories)
            confidence = self._confidence(event)
            for pair in pairs:
                symbol = pair_symbol(pair)
                if symbol not in symbols:
                    continue
                observations.append(
                    ConfirmationObservation(
                        source=self.source_name,
                        pair=pair,
                        timestamp=now_timestamp(),
                        sentiment_score=sentiment * confidence,
                        news_volume_score=confidence,
                        trending_score=self._metric(event, "trending"),
                        risk_score=risk * confidence,
                        relevance_score=1.0,
                        novelty_score=0.8,
                        source_quality_score=0.85,
                        event_type=",".join(sorted(categories)) or "calendar_event",
                        external_id=str(event.get("id", event.get("_id", ""))),
                        metadata={"event_timestamp": event_timestamp},
                    )
                )
        return observations

    @staticmethod
    def _symbols(event: dict) -> set[str]:
        coins = event.get("coins", event.get("coin", []))
        if isinstance(coins, dict):
            coins = [coins]
        return {
            str(coin.get("symbol", coin.get("code", ""))).upper()
            for coin in coins
            if isinstance(coin, dict)
        }

    @staticmethod
    def _categories(event: dict) -> set[str]:
        categories = event.get("categories", event.get("category", []))
        if isinstance(categories, (str, dict)):
            categories = [categories]
        return {
            str(category.get("name", category) if isinstance(category, dict) else category).lower()
            for category in categories
        }

    @staticmethod
    def _event_timestamp(event: dict) -> int:
        raw = event.get("date_event", event.get("dateEvent", event.get("date", "")))
        if not raw:
            return 0
        try:
            return int(datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp())
        except ValueError:
            return 0

    @staticmethod
    def _direction(categories: set[str]) -> tuple[float, float]:
        text = " ".join(categories)
        if any(category in text for category in NEGATIVE_CATEGORIES):
            return -0.7, 0.75
        if any(category in text for category in POSITIVE_CATEGORIES):
            return 0.6, 0.0
        return 0.0, 0.0

    @staticmethod
    def _metric(event: dict, name: str) -> float:
        value = event.get(f"{name}_score", event.get(f"{name}Score", 0.0))
        return clamp(float(value or 0.0) / 10.0, 0.0, 1.0)

    def _confidence(self, event: dict) -> float:
        value = event.get("confidence", event.get("confidence_score", 50.0))
        return clamp(float(value or 0.0) / 100.0, 0.1, 1.0)
