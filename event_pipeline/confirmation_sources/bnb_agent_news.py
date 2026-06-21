from __future__ import annotations

import hashlib

from event_pipeline.confirmation_sources.base import (
    ConfirmationObservation,
    ConfirmationSource,
    JsonHttpClient,
    clamp,
    now_timestamp,
    pair_symbol,
)
from event_pipeline.providers.bnb_agent_sdk import BnbNewsItem, normalize_news_items


class BnbAgentNewsSource(ConfirmationSource):
    source_name = "bnb_agent_news"

    positive_terms = {
        "adoption",
        "approval",
        "breakout",
        "bullish",
        "growth",
        "inflow",
        "integration",
        "launch",
        "partnership",
        "rally",
        "recovery",
        "upgrade",
    }
    negative_terms = {
        "bearish",
        "breach",
        "crash",
        "delist",
        "exploit",
        "hack",
        "halt",
        "lawsuit",
        "liquidation",
        "outflow",
        "regulatory",
        "selloff",
    }

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8003",
        aliases: dict[str, list[str]] | None = None,
        client: JsonHttpClient | None = None,
        max_results: int = 10,
        source_quality: float = 0.75,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.aliases = aliases or {}
        self.client = client or JsonHttpClient(timeout_seconds=20, max_attempts=2)
        self.max_results = max(1, min(int(max_results), 25))
        self.source_quality = clamp(source_quality, 0.0, 1.0)
        self.collection_failures: list[dict[str, str]] = []

    def collect(self, pairs: list[str]) -> list[ConfirmationObservation]:
        self.collection_failures = []
        timestamp = now_timestamp()
        observations: list[ConfirmationObservation] = []
        for pair in pairs:
            query = self._query(pair)
            try:
                payload = self.client.request_json(
                    "POST",
                    f"{self.base_url}/search",
                    body={"query": query, "max_results": self.max_results},
                )
                items = normalize_news_items(payload.get("results", []), limit=self.max_results)
                if not payload.get("success", True):
                    raise RuntimeError(str(payload.get("error") or "search failed"))
            except Exception as exc:
                self.collection_failures.append({"pair": pair, "error": str(exc)})
                continue
            if not items:
                continue
            observations.append(self._observation(pair, query, items, timestamp))
        return observations

    def _query(self, pair: str) -> str:
        symbol = pair_symbol(pair)
        terms = self.aliases.get(symbol, [symbol])
        quoted_terms = " OR ".join(f'"{term}"' for term in terms[:4])
        return f"({quoted_terms}) crypto market news trading signal"

    def _observation(
        self,
        pair: str,
        query: str,
        items: list[BnbNewsItem],
        timestamp: int,
    ) -> ConfirmationObservation:
        symbol = pair_symbol(pair)
        sentiment = self._sentiment_score(items)
        relevance = self._relevance_score(symbol, items)
        sources = sorted({item.source for item in items if item.source})
        digest = hashlib.sha1(
            "|".join(item.url or item.title for item in items).encode("utf-8")
        ).hexdigest()[:16]
        return ConfirmationObservation(
            source=self.source_name,
            pair=pair,
            timestamp=timestamp,
            sentiment_score=sentiment,
            news_volume_score=clamp(len(items) / self.max_results, 0.0, 1.0),
            trending_score=clamp(max(sentiment, 0.0) * 0.4 + min(len(items), 10) / 10.0 * 0.6),
            risk_score=clamp(max(-sentiment, 0.0) * 0.6),
            relevance_score=relevance,
            novelty_score=clamp(len(sources) / max(len(items), 1), 0.0, 1.0),
            source_quality_score=self.source_quality,
            event_type="bnb_agent_news",
            external_id=f"bnb_agent_news:{symbol}:{digest}",
            metadata={
                "query": query,
                "result_count": len(items),
                "sources": sources[:8],
                "headlines": [item.title for item in items[:5] if item.title],
                "sdk_boundary": "direct_read_only",
            },
        )

    def _sentiment_score(self, items: list[BnbNewsItem]) -> float:
        score = 0
        for item in items:
            text = f"{item.title} {item.body}".lower()
            score += sum(1 for term in self.positive_terms if term in text)
            score -= sum(1 for term in self.negative_terms if term in text)
        return clamp(score / max(len(items) * 2, 1), -1.0, 1.0)

    def _relevance_score(self, symbol: str, items: list[BnbNewsItem]) -> float:
        aliases = [symbol, *self.aliases.get(symbol, [])]
        needles = [alias.lower() for alias in aliases if alias]
        if not needles:
            return 0.5
        relevant = 0
        for item in items:
            text = f"{item.title} {item.body}".lower()
            if any(needle in text for needle in needles):
                relevant += 1
        return clamp(relevant / max(len(items), 1), 0.0, 1.0)
