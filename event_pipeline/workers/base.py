from __future__ import annotations

from abc import ABC, abstractmethod

import pandas as pd


class PipelineWorker(ABC):
    @abstractmethod
    def run(self, *args, **kwargs) -> pd.DataFrame:
        raise NotImplementedError
