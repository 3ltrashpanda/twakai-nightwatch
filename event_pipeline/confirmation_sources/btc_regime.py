from __future__ import annotations

from pathlib import Path

import pandas as pd

from event_pipeline.confirmation_sources.base import (
    ConfirmationObservation,
    ConfirmationSource,
    clamp,
    now_timestamp,
)


class BtcRegimeSource(ConfirmationSource):
    source_name = "btc_regime"

    def __init__(self, data_dir: Path, timeframe: str = "5m") -> None:
        self.path = data_dir / f"BTC_USDT-{timeframe}.feather"

    def collect(self, pairs: list[str]) -> list[ConfirmationObservation]:
        frame = pd.read_feather(self.path).sort_values("date")
        close = pd.to_numeric(frame["close"], errors="coerce").dropna()
        if len(close) < 289:
            return []
        return_1h = close.iloc[-1] / close.iloc[-13] - 1.0
        return_24h = close.iloc[-1] / close.iloc[-289] - 1.0
        realized_vol = close.pct_change().tail(288).std() * (288**0.5)
        sentiment = clamp(return_1h / 0.02 * 0.4 + return_24h / 0.08 * 0.6)
        risk = clamp((realized_vol - 0.04) / 0.08, 0.0, 1.0)
        return [
            ConfirmationObservation(
                source=self.source_name,
                pair=pair,
                timestamp=now_timestamp(),
                sentiment_score=sentiment,
                risk_score=risk,
                relevance_score=0.9 if pair != "BTC/USDT" else 1.0,
                novelty_score=clamp(abs(return_1h) / 0.03, 0.0, 1.0),
                source_quality_score=1.0,
                event_type="market_regime",
                external_id=f"btc:{int(frame.iloc[-1]['date'].timestamp())}",
                metadata={
                    "return_1h": return_1h,
                    "return_24h": return_24h,
                    "realized_volatility": realized_vol,
                },
            )
            for pair in pairs
        ]
