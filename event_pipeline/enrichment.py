from __future__ import annotations

from pathlib import Path
import time

import numpy as np
import pandas as pd


CONFIRMATION_COLUMNS = [
    "pair",
    "timestamp",
    "sentiment_score",
    "news_volume_score",
    "trending_score",
    "risk_score",
    "source_count",
]

OPTIONAL_CONFIRMATION_COLUMNS = {
    "relevance_score": 1.0,
    "novelty_score": 0.0,
    "source_quality_score": 1.0,
}


class JsonlConfirmationProvider:
    """Loads normalized news, sentiment, trending, and risk observations."""

    def __init__(self, path: Path, max_age_seconds: int = 6 * 60 * 60) -> None:
        self.path = path
        self.max_age_seconds = max_age_seconds

    def load(self) -> pd.DataFrame:
        if not self.path.exists():
            return empty_confirmations()
        frame = pd.read_json(self.path, lines=True)
        missing = set(CONFIRMATION_COLUMNS) - set(frame.columns)
        if missing:
            raise ValueError(f"confirmation input missing columns: {sorted(missing)}")
        for column, default in OPTIONAL_CONFIRMATION_COLUMNS.items():
            if column not in frame:
                frame[column] = default
        frame = frame[CONFIRMATION_COLUMNS + list(OPTIONAL_CONFIRMATION_COLUMNS)].copy()
        for column in ("sentiment_score", "news_volume_score", "trending_score", "risk_score"):
            frame[column] = pd.to_numeric(frame[column], errors="coerce").fillna(0.0).clip(-1.0, 1.0)
        for column in OPTIONAL_CONFIRMATION_COLUMNS:
            frame[column] = pd.to_numeric(frame[column], errors="coerce").fillna(0.0).clip(0.0, 1.0)
        frame["source_count"] = pd.to_numeric(frame["source_count"], errors="coerce").fillna(0).astype(int)
        frame["timestamp"] = pd.to_numeric(frame["timestamp"], errors="coerce").fillna(0).astype(int)
        now = int(time.time())
        frame = frame[frame["timestamp"] <= now + 300].copy()
        age = (now - frame["timestamp"]).clip(lower=0)
        frame = frame[age <= self.max_age_seconds].copy()
        age = (now - frame["timestamp"]).clip(lower=0)
        frame["freshness_score"] = np.exp(-age / max(self.max_age_seconds, 1))
        return frame.sort_values("timestamp").groupby("pair", as_index=False).tail(1).reset_index(drop=True)


def empty_confirmations() -> pd.DataFrame:
    return pd.DataFrame(
        columns=CONFIRMATION_COLUMNS + list(OPTIONAL_CONFIRMATION_COLUMNS) + ["freshness_score"]
    )
