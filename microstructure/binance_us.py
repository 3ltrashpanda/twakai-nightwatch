from __future__ import annotations

import time

from event_pipeline.confirmation_sources.base import JsonHttpClient
from microstructure.models import BookSnapshot, TradePrint


class BinanceUsMicrostructureClient:
    def __init__(
        self,
        base_url: str = "https://api.binance.us",
        depth_levels: int = 20,
        client: JsonHttpClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.depth_levels = depth_levels
        self.client = client or JsonHttpClient(timeout_seconds=10, max_attempts=2)

    def fetch_book(self, pair: str) -> BookSnapshot:
        payload = self.client.request_json(
            "GET",
            f"{self.base_url}/api/v3/depth",
            params={"symbol": pair.replace("/", ""), "limit": self.depth_levels},
        )
        return BookSnapshot(
            pair=pair,
            timestamp_ms=int(time.time() * 1000),
            bids=tuple((float(price), float(quantity)) for price, quantity in payload["bids"]),
            asks=tuple((float(price), float(quantity)) for price, quantity in payload["asks"]),
        )

    def fetch_trades(
        self,
        pair: str,
        *,
        after_trade_id: int | None = None,
    ) -> list[TradePrint]:
        payload = self.client.request_json(
            "GET",
            f"{self.base_url}/api/v3/aggTrades",
            params={"symbol": pair.replace("/", ""), "limit": 1000},
        )
        trades = [
            TradePrint(
                pair=pair,
                trade_id=int(row["a"]),
                timestamp_ms=int(row["T"]),
                price=float(row["p"]),
                quantity=float(row["q"]),
                buyer_is_maker=bool(row["m"]),
            )
            for row in payload
        ]
        if after_trade_id is not None:
            trades = [trade for trade in trades if trade.trade_id > after_trade_id]
        return trades
