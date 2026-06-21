from __future__ import annotations

from pathlib import Path

import pandas as pd

from event_pipeline.providers.base import IngestionProvider
from user_data.strategies.event_strategy_base import EventStrategyMixin


class FeatherOHLCVProvider(IngestionProvider):
    provider_name = "feather_ohlcv"

    def __init__(self, data_dir: Path, max_rows: int | None = None) -> None:
        self.data_dir = data_dir
        self.max_rows = max_rows
        self.feature_builder = EventStrategyMixin()

    def load_frames(self, timeframe: str, pair_limit: int | None = None) -> dict[str, pd.DataFrame]:
        pattern = f"*_{'USDT'}-{timeframe}.feather"
        files = sorted(self.data_dir.glob(pattern))
        if pair_limit is not None:
            files = files[:pair_limit]
        frames: dict[str, pd.DataFrame] = {}
        for path in files:
            pair = path.name.replace(f"-{timeframe}.feather", "").replace("_", "/")
            frame = pd.read_feather(path).sort_values("date").reset_index(drop=True)
            if self.max_rows is not None:
                frame = frame.tail(self.max_rows).reset_index(drop=True)
            frame = self.feature_builder.add_event_indicators(frame)
            frames[pair] = frame
        return frames
