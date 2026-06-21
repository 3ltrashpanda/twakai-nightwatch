from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class BookSnapshot:
    pair: str
    timestamp_ms: int
    bids: tuple[tuple[float, float], ...]
    asks: tuple[tuple[float, float], ...]

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class TradePrint:
    pair: str
    trade_id: int
    timestamp_ms: int
    price: float
    quantity: float
    buyer_is_maker: bool

    @property
    def aggressor_sign(self) -> int:
        return -1 if self.buyer_is_maker else 1

    @property
    def notional(self) -> float:
        return self.price * self.quantity

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class MicrostructureWindow:
    pair: str
    started_at_ms: int
    ended_at_ms: int
    samples: int
    trades: int
    mid_return_bps: float
    realized_volatility_bps: float
    average_spread_bps: float
    average_book_imbalance: float
    average_microprice_edge_bps: float
    trade_flow_imbalance: float
    order_flow_imbalance: float
    pressure_score: float
    persistence: float
    signal: str

    def to_dict(self) -> dict:
        return asdict(self)
