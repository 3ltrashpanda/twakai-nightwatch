from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from event_pipeline.key_levels import detect_key_levels, resample_completed


class KeyLevelTests(unittest.TestCase):
    def _oscillating_frame(self, periods: int = 240, freq: str = "1h") -> pd.DataFrame:
        index = pd.date_range("2026-01-01", periods=periods, freq=freq, tz="UTC")
        close = 100 + np.sin(np.arange(periods) * np.pi / 6) * 5
        return pd.DataFrame(
            {
                "date": index,
                "open": close - 0.2,
                "high": close + 0.5,
                "low": close - 0.5,
                "close": close,
                "volume": np.full(periods, 1000.0),
            }
        )

    def test_repeated_nearby_reactions_form_significant_zones(self):
        hourly = self._oscillating_frame()
        book = detect_key_levels(
            "TEST/USDT",
            {"1h": hourly},
            now=int(pd.Timestamp("2026-02-01", tz="UTC").timestamp()),
        )
        self.assertGreaterEqual(book["level_count"], 2)
        strongest = book["levels"][0]
        self.assertGreaterEqual(strongest["reactions"], 2)
        self.assertIn(strongest["kind"], {"support", "resistance", "pivot"})

    def test_cross_timeframe_confluence_increases_significance(self):
        hourly = self._oscillating_frame()
        four_hour = resample_completed(
            hourly,
            "4h",
            now=pd.Timestamp("2026-02-01", tz="UTC"),
        )
        single = detect_key_levels(
            "TEST/USDT",
            {"1h": hourly},
            now=int(pd.Timestamp("2026-02-01", tz="UTC").timestamp()),
        )
        confluence = detect_key_levels(
            "TEST/USDT",
            {"1h": hourly, "4h": four_hour},
            now=int(pd.Timestamp("2026-02-01", tz="UTC").timestamp()),
        )
        self.assertGreater(
            confluence["levels"][0]["significance"],
            single["levels"][0]["significance"],
        )

    def test_resampling_excludes_incomplete_candle(self):
        frame = self._oscillating_frame(periods=10)
        resampled = resample_completed(
            frame,
            "4h",
            now=pd.Timestamp("2026-01-01 09:30:00", tz="UTC"),
        )
        self.assertEqual(list(resampled["date"].dt.hour), [0, 4])

    def test_higher_timeframes_dominate_level_significance(self):
        hourly = self._oscillating_frame(periods=720)
        daily = self._oscillating_frame(periods=80, freq="1D")
        hourly_book = detect_key_levels(
            "TEST/USDT",
            {"1h": hourly},
            now=int(pd.Timestamp("2026-04-01", tz="UTC").timestamp()),
        )
        daily_book = detect_key_levels(
            "TEST/USDT",
            {"1d": daily},
            minimum_reactions=1,
            now=int(pd.Timestamp("2026-04-01", tz="UTC").timestamp()),
        )
        self.assertGreater(
            daily_book["levels"][0]["significance"],
            hourly_book["levels"][0]["significance"] / 4,
        )


if __name__ == "__main__":
    unittest.main()
