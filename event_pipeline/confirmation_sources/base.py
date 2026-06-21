from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
import json
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class ConfirmationObservation:
    source: str
    pair: str
    timestamp: int
    sentiment_score: float = 0.0
    news_volume_score: float = 0.0
    trending_score: float = 0.0
    risk_score: float = 0.0
    relevance_score: float = 1.0
    novelty_score: float = 0.0
    source_quality_score: float = 1.0
    event_type: str = "market_context"
    external_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ConfirmationSource(ABC):
    source_name = "base"

    @abstractmethod
    def collect(self, pairs: list[str]) -> list[ConfirmationObservation]:
        raise NotImplementedError


class JsonHttpClient:
    def __init__(
        self,
        timeout_seconds: int = 15,
        user_agent: str = "event-router/1.0",
        max_attempts: int = 3,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.user_agent = user_agent
        self.max_attempts = max_attempts

    def request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        if params:
            query = urlencode([(key, value) for key, value in params.items() if value is not None])
            url = f"{url}?{query}"
        request_headers = {"Accept": "application/json", "User-Agent": self.user_agent}
        request_headers.update(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=request_headers, method=method.upper())
        for attempt in range(self.max_attempts):
            try:
                with urlopen(request, timeout=self.timeout_seconds) as response:
                    return json.loads(response.read().decode("utf-8"))
            except HTTPError as exc:
                retryable = exc.code == 429 or 500 <= exc.code < 600
                if not retryable or attempt + 1 >= self.max_attempts:
                    raise
                retry_after = exc.headers.get("Retry-After")
                delay = float(retry_after) if retry_after and retry_after.isdigit() else 2**attempt
                time.sleep(min(delay, 10.0))
            except URLError:
                if attempt + 1 >= self.max_attempts:
                    raise
                time.sleep(2**attempt)
        raise RuntimeError("HTTP request exhausted retries")


def now_timestamp() -> int:
    return int(time.time())


def clamp(value: float, low: float = -1.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


def pair_symbol(pair: str) -> str:
    return pair.split("/", 1)[0].upper()
