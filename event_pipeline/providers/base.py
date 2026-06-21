from __future__ import annotations

from abc import ABC, abstractmethod

import pandas as pd


class IngestionProvider(ABC):
    provider_name = "base"

    @abstractmethod
    def load_frames(self, timeframe: str, pair_limit: int | None = None) -> dict[str, pd.DataFrame]:
        raise NotImplementedError
