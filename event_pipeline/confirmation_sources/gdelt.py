from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import time
from urllib.error import HTTPError

from event_pipeline.confirmation_sources.base import (
    ConfirmationObservation,
    ConfirmationSource,
    JsonHttpClient,
    clamp,
    now_timestamp,
    pair_symbol,
)


class GdeltSource(ConfirmationSource):
    source_name = "gdelt"
    endpoint = "https://api.gdeltproject.org/api/v2/doc/doc"

    def __init__(
        self,
        aliases: dict[str, list[str]] | None = None,
        timespan: str = "6h",
        quality: float = 0.65,
        client: JsonHttpClient | None = None,
        cache_file: Path | None = None,
        cooldown_seconds: int = 3600,
        cache_max_age_seconds: int = 21600,
    ) -> None:
        self.aliases = aliases or {}
        self.timespan = timespan
        self.quality = quality
        self.client = client or JsonHttpClient()
        self.cache_file = cache_file
        self.cooldown_seconds = cooldown_seconds
        self.cache_max_age_seconds = cache_max_age_seconds
        self.collection_failures: list[dict[str, str]] = []

    def collect(self, pairs: list[str]) -> list[ConfirmationObservation]:
        self.collection_failures = []
        cache = self._load_cache()
        now = now_timestamp()
        if int(cache.get("retry_after", 0)) > now:
            return self._cached_observations(cache, pairs, now)
        observations = []
        for pair in pairs:
            symbol = pair_symbol(pair)
            terms = self.aliases.get(symbol, [symbol])
            query = " OR ".join(f'"{term}"' for term in terms)
            try:
                tone = self._timeline(query, "TimelineTone")
                volume = self._timeline(query, "TimelineVolRaw")
            except Exception as exc:
                self.collection_failures.append({"pair": pair, "error": str(exc)})
                if isinstance(exc, HTTPError) and exc.code == 429:
                    cache["retry_after"] = now + self.cooldown_seconds
                    self._save_cache(cache)
                    collected_pairs = {observation.pair for observation in observations}
                    observations.extend(
                        self._cached_observations(
                            cache,
                            [item for item in pairs if item not in collected_pairs],
                            now,
                        )
                    )
                    break
                cached = self._cached_observation(cache, pair, now)
                if cached:
                    observations.append(cached)
                continue
            tone_value = self._latest_value(tone)
            volume_value = self._volume_score(volume)
            observation = ConfirmationObservation(
                source=self.source_name,
                pair=pair,
                timestamp=now_timestamp(),
                sentiment_score=clamp(tone_value / 10.0),
                news_volume_score=volume_value,
                relevance_score=0.75,
                novelty_score=volume_value,
                source_quality_score=self.quality,
                event_type="news",
                external_id=f"{symbol}:{self.timespan}",
            )
            observations.append(observation)
            cache.setdefault("observations", {})[pair] = asdict(observation)
            cache["retry_after"] = 0
            self._save_cache(cache)
        return observations

    def _load_cache(self) -> dict:
        if not self.cache_file or not self.cache_file.exists():
            return {"retry_after": 0, "observations": {}}
        try:
            return json.loads(self.cache_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {"retry_after": 0, "observations": {}}

    def _save_cache(self, cache: dict) -> None:
        if not self.cache_file:
            return
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.cache_file.with_suffix(f"{self.cache_file.suffix}.tmp")
        temporary.write_text(json.dumps(cache, sort_keys=True) + "\n", encoding="ascii")
        temporary.replace(self.cache_file)

    def _cached_observations(
        self,
        cache: dict,
        pairs: list[str],
        now: int,
    ) -> list[ConfirmationObservation]:
        return [
            observation
            for pair in pairs
            if (observation := self._cached_observation(cache, pair, now)) is not None
        ]

    def _cached_observation(
        self,
        cache: dict,
        pair: str,
        now: int,
    ) -> ConfirmationObservation | None:
        row = cache.get("observations", {}).get(pair)
        if not row or now - int(row.get("timestamp", 0)) > self.cache_max_age_seconds:
            return None
        metadata = dict(row.get("metadata", {}))
        metadata["cached"] = True
        row = {**row, "metadata": metadata}
        return ConfirmationObservation(**row)

    def _timeline(self, query: str, mode: str) -> dict:
        return self.client.request_json(
            "GET",
            self.endpoint,
            params={
                "query": query,
                "mode": mode,
                "format": "json",
                "timespan": self.timespan,
                "maxrecords": 250,
            },
        )

    @staticmethod
    def _series(payload: dict) -> list[dict]:
        timeline = payload.get("timeline", [])
        if timeline and isinstance(timeline[0], dict) and "data" in timeline[0]:
            return timeline[0].get("data", [])
        return timeline if isinstance(timeline, list) else []

    def _latest_value(self, payload: dict) -> float:
        series = self._series(payload)
        return float(series[-1].get("value", 0.0)) if series else 0.0

    def _volume_score(self, payload: dict) -> float:
        series = self._series(payload)
        values = [float(row.get("value", 0.0)) for row in series]
        if not values:
            return 0.0
        baseline = sum(values[:-1]) / max(len(values) - 1, 1)
        if baseline <= 0:
            return clamp(values[-1] / 10.0, 0.0, 1.0)
        return clamp((values[-1] / baseline - 1.0) / 3.0, 0.0, 1.0)
