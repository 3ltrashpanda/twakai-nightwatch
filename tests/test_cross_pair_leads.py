import unittest

import numpy as np
import pandas as pd

from scripts.analyze_cross_pair_leads import evaluate_relationship, safe_corr


class CrossPairLeadTests(unittest.TestCase):
    def test_detects_synthetic_leader(self):
        rng = np.random.default_rng(42)
        periods = 1200
        index = pd.date_range("2026-01-01", periods=periods, freq="min", tz="UTC")
        leader = rng.normal(0.0, 0.01, periods)
        btc = rng.normal(0.0, 0.005, periods)
        target = np.roll(leader, 2) * 0.8 + btc * 0.4 + rng.normal(0.0, 0.002, periods)
        frame = pd.DataFrame(
            {
                "BTC": btc,
                "LEAD": leader,
                "TARGET": target,
            },
            index=index,
        )

        result = evaluate_relationship(
            frame,
            leader="LEAD",
            target="TARGET",
            lag=2,
            windows=4,
            shock_quantile=0.90,
        )

        self.assertGreater(result["residual_corr"], 0.9)
        self.assertGreaterEqual(result["stability_score"], 0.75)
        self.assertGreater(result["shock_hit_rate"], 0.9)

    def test_safe_corr_returns_zero_for_flat_series(self):
        index = pd.date_range("2026-01-01", periods=20, freq="min", tz="UTC")
        left = pd.Series(np.ones(20), index=index)
        right = pd.Series(np.arange(20), index=index)

        self.assertEqual(safe_corr(left, right), 0.0)


if __name__ == "__main__":
    unittest.main()
