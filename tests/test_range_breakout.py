from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from user_data.strategies.event_strategy_base import EventStrategyMixin


class RangeBreakoutTests(unittest.TestCase):
    def _frame(self) -> pd.DataFrame:
        rows = 80
        close = np.full(rows, 100.0)
        return pd.DataFrame(
            {
                "date": pd.date_range(
                    "2026-06-01",
                    periods=rows,
                    freq="5min",
                    tz="UTC",
                ),
                "open": close.copy(),
                "high": np.full(rows, 100.5),
                "low": np.full(rows, 99.5),
                "close": close,
                "volume": np.full(rows, 1000.0),
            }
        )

    def test_range_excludes_current_breakout_candle(self):
        frame = self._frame()
        frame.loc[60, ["open", "high", "low", "close", "volume"]] = [
            100.0,
            102.0,
            99.9,
            101.5,
            2500.0,
        ]
        enriched = EventStrategyMixin().add_event_indicators(frame)

        self.assertAlmostEqual(enriched.loc[60, "rolling_range_high"], 100.5)
        self.assertTrue(bool(enriched.loc[60, "event_range_breakout"]))
        self.assertAlmostEqual(enriched.loc[61, "rolling_range_high"], 102.0)

    def test_failed_downside_break_reclaim_is_detected(self):
        frame = self._frame()
        frame.loc[60, ["open", "high", "low", "close", "volume"]] = [
            99.7,
            100.2,
            98.8,
            99.8,
            2200.0,
        ]
        enriched = EventStrategyMixin().add_event_indicators(frame)

        self.assertTrue(
            bool(enriched.loc[60, "event_failed_range_breakdown_reclaim"])
        )
        self.assertFalse(bool(enriched.loc[60, "event_range_breakdown"]))

    def test_failed_upside_break_rejection_is_detected(self):
        frame = self._frame()
        frame.loc[60, ["open", "high", "low", "close", "volume"]] = [
            100.3,
            101.2,
            99.8,
            100.2,
            2200.0,
        ]
        enriched = EventStrategyMixin().add_event_indicators(frame)

        self.assertTrue(
            bool(enriched.loc[60, "event_failed_range_breakout_rejection"])
        )
        self.assertFalse(bool(enriched.loc[60, "event_range_breakout"]))


if __name__ == "__main__":
    unittest.main()
