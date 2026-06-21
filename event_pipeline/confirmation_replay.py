from __future__ import annotations

import math

import numpy as np
import pandas as pd


def confirmation_score(frame: pd.DataFrame) -> pd.Series:
    freshness = np.exp(
        -frame["snapshot_age_seconds"].clip(lower=0) / 21600.0
    )
    source_weight = (frame["source_count"] / 3.0).clip(upper=1.0)
    raw = (
        frame["sentiment_score"] * 0.30
        + frame["news_volume_score"] * 0.15
        + frame["trending_score"] * 0.20
        + frame["novelty_score"] * 0.10
        - frame["risk_score"].clip(lower=0) * 0.50
    )
    return (
        raw
        * freshness
        * source_weight
        * frame["relevance_score"]
        * frame["source_quality_score"]
    ).clip(lower=-0.50, upper=0.25)


def align_snapshots_to_candles(
    candles: pd.DataFrame,
    snapshots: pd.DataFrame,
    *,
    max_age_seconds: int = 21600,
) -> pd.DataFrame:
    left = candles.sort_values("candle_timestamp").copy()
    right = snapshots.sort_values("ingested_at").copy()
    aligned = pd.merge_asof(
        left,
        right,
        left_on="candle_timestamp",
        right_on="ingested_at",
        direction="backward",
        tolerance=max_age_seconds,
    )
    aligned = aligned.dropna(subset=["ingested_at"]).copy()
    aligned["ingested_at"] = aligned["ingested_at"].astype(int)
    aligned["observed_at"] = aligned["observed_at"].astype(int)
    aligned["snapshot_age_seconds"] = (
        aligned["candle_timestamp"] - aligned["observed_at"]
    ).clip(lower=0)
    aligned["confirmation_score"] = confirmation_score(aligned)
    aligned["lookahead_violation"] = (
        aligned["ingested_at"] > aligned["candle_timestamp"]
    )
    aligned["risk_bucket"] = pd.cut(
        aligned["risk_score"],
        bins=[-math.inf, 0.4, 0.75, math.inf],
        labels=["low", "medium", "high"],
        right=False,
    ).astype(str)
    return aligned
