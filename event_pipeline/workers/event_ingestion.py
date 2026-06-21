from __future__ import annotations

import math

import numpy as np
import pandas as pd

from event_pipeline.workers.base import PipelineWorker


class EventIngestionWorker(PipelineWorker):
    def __init__(self, event_columns: tuple[str, ...]) -> None:
        self.event_columns = event_columns

    def run(self, pair: str, timeframe: str, frame: pd.DataFrame) -> pd.DataFrame:
        metrics = self._reaction_metric_columns(frame)
        base = pd.DataFrame(
            {
                "pair": pair,
                "timeframe": timeframe,
                "timestamp": pd.to_datetime(frame["date"], utc=True).map(
                    lambda value: int(value.timestamp())
                ),
                "trend_regime": frame.get("trend_regime", "unknown"),
                "volatility_regime": frame.get("volatility_regime", "unknown"),
                "volume_regime": frame.get("volume_regime", "unknown"),
                "cycle_phase": frame.get("cycle_phase", "unknown"),
                "cycle_context": frame.get("cycle_context", "unknown"),
                "trending_identifier": frame.get("trending_identifier", "unknown"),
                "regression_trend": frame.get("regression_trend", "unknown"),
                "harmonic_pattern": frame.get("harmonic_pattern", "unknown"),
                "harmonic_context": frame.get("harmonic_context", "unknown"),
                "close": frame["close"].astype(float),
                "rel_volume": self._finite_series(frame.get("rel_volume"), 0.0, frame.index),
                "rsi": self._finite_series(frame.get("rsi"), 0.0, frame.index),
                "adx": self._finite_series(frame.get("adx"), 0.0, frame.index),
                "forward_return_3": metrics["forward_return_3"],
                "forward_return_12": metrics["forward_return_12"],
                "forward_return_24": metrics["forward_return_24"],
                "mfe_12": metrics["mfe_12"],
                "mae_12": metrics["mae_12"],
            }
        )
        base["strength"] = self._event_strength_series(frame)

        rows: list[pd.DataFrame] = []
        for event_name in self.event_columns:
            active_mask = frame[event_name].fillna(False)
            active = base.loc[active_mask].copy()
            if active.empty:
                continue
            active["event_name"] = event_name
            rows.append(active)
        if not rows:
            return pd.DataFrame(
                columns=[
                    "pair",
                    "timeframe",
                    "timestamp",
                    "event_name",
                    "trend_regime",
                    "volatility_regime",
                    "volume_regime",
                    "cycle_phase",
                    "cycle_context",
                    "trending_identifier",
                    "regression_trend",
                    "harmonic_pattern",
                    "harmonic_context",
                    "close",
                    "strength",
                    "rel_volume",
                    "rsi",
                    "adx",
                    "forward_return_3",
                    "forward_return_12",
                    "forward_return_24",
                    "mfe_12",
                    "mae_12",
                ]
            )
        return pd.concat(rows, ignore_index=True)[
            [
                "pair",
                "timeframe",
                "timestamp",
                "event_name",
                "trend_regime",
                "volatility_regime",
                "volume_regime",
                "cycle_phase",
                "cycle_context",
                "trending_identifier",
                "regression_trend",
                "harmonic_pattern",
                "harmonic_context",
                "close",
                "strength",
                "rel_volume",
                "rsi",
                "adx",
                "forward_return_3",
                "forward_return_12",
                "forward_return_24",
                "mfe_12",
                "mae_12",
            ]
        ]

    def _reaction_metric_columns(self, frame: pd.DataFrame) -> pd.DataFrame:
        close = frame["close"].astype(float)
        last_close = close.iloc[-1]
        metrics = pd.DataFrame(index=frame.index)
        for steps in (3, 12, 24):
            future_close = close.shift(-steps).fillna(last_close)
            metrics[f"forward_return_{steps}"] = (future_close / close) - 1.0
        future_high = (
            frame["high"].astype(float).shift(-1).iloc[::-1].rolling(12, min_periods=1).max().iloc[::-1]
        )
        future_low = (
            frame["low"].astype(float).shift(-1).iloc[::-1].rolling(12, min_periods=1).min().iloc[::-1]
        )
        metrics["mfe_12"] = (future_high.fillna(close) / close) - 1.0
        metrics["mae_12"] = (future_low.fillna(close) / close) - 1.0
        return metrics

    def _reaction_metrics(self, frame: pd.DataFrame, idx: int) -> dict[str, float]:
        close = float(frame.iloc[idx]["close"])
        horizons = {}
        for steps in (3, 12, 24):
            end_idx = min(idx + steps, len(frame) - 1)
            future_close = float(frame.iloc[end_idx]["close"])
            horizons[f"forward_return_{steps}"] = (future_close / close) - 1.0
        future_window = frame.iloc[idx + 1 : min(idx + 13, len(frame))]
        if future_window.empty:
            horizons["mfe_12"] = 0.0
            horizons["mae_12"] = 0.0
        else:
            horizons["mfe_12"] = (float(future_window["high"].max()) / close) - 1.0
            horizons["mae_12"] = (float(future_window["low"].min()) / close) - 1.0
        return horizons

    def _event_strength(self, row: pd.Series) -> float:
        rel_volume = self._finite_float(row.get("rel_volume"), 0.0)
        rsi_distance = abs(self._finite_float(row.get("rsi"), 50.0) - 50.0) / 50.0
        adx = self._finite_float(row.get("adx"), 0.0) / 50.0
        return rel_volume + rsi_distance + adx

    def _event_strength_series(self, frame: pd.DataFrame) -> pd.Series:
        rel_volume = self._finite_series(frame.get("rel_volume"), 0.0, frame.index)
        rsi_distance = (self._finite_series(frame.get("rsi"), 50.0, frame.index) - 50.0).abs() / 50.0
        adx = self._finite_series(frame.get("adx"), 0.0, frame.index) / 50.0
        return rel_volume + rsi_distance + adx

    def _finite_series(self, values: object, default: float, index: pd.Index) -> pd.Series:
        if values is None:
            return pd.Series(default, index=index)
        series = pd.to_numeric(values, errors="coerce")
        return series.mask(~np.isfinite(series), default).fillna(default)

    def _finite_float(self, value: object, default: float) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        if math.isfinite(number):
            return number
        return default
