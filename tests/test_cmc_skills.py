from __future__ import annotations

from datetime import date
import unittest

from event_pipeline.cmc_skills import (
    altcoin_breakout_scanner_spot,
    detect_oi_dark_flow_setup,
    macro_news_aggregator,
)


class CmcSkillTests(unittest.TestCase):
    def test_dark_flow_detects_deleveraging_and_squeeze_watch(self):
        result = detect_oi_dark_flow_setup(
            {
                "totalOpenInterest": {"percentage_change_24h": "-2.5%"},
                "totalVolume": {"pct_change_prev_24h_vs_prior_24h": "+18%"},
                "fundingRate": {"current": "-0.01"},
                "btc_liquidations": {
                    "total_usd_24h": {"long": "10 M", "short": "20 M"}
                },
            }
        )
        self.assertIn("deleveraging", result["setup"])
        self.assertIn("short_squeeze_watch", result["setup"])
        self.assertFalse(result["direct_trade_trigger"])

    def test_breakout_scanner_separates_breakout_and_reversal(self):
        result = altcoin_breakout_scanner_spot(
            {
                "AAA": {
                    "moving_averages": {
                        "exponential_moving_average_7_day": "10",
                        "exponential_moving_average_30_day": "9",
                    },
                    "macd": {"histogram": "1"},
                    "rsi": {"rsi14": "60"},
                    "pivotPoint": "11",
                },
                "BBB": {
                    "moving_averages": {
                        "exponential_moving_average_7_day": "10",
                        "exponential_moving_average_30_day": "12",
                    },
                    "macd": {"histogram": "-1"},
                    "rsi": {"rsi14": "25"},
                    "pivotPoint": "9",
                },
            },
            {"rsi": {"rsi14": "55"}, "macd": {"histogram": "1"}},
        )
        self.assertEqual(result["candidates"][0]["state"], "breakout_candidate")
        self.assertEqual(result["candidates"][1]["state"], "oversold_reversal_watch")

    def test_macro_aggregator_flags_near_fomc(self):
        result = macro_news_aggregator(
            {
                "upcomingEventNews": {
                    "rows": [
                        ["FOMC Decision", "Major event", "https://example.com", "10 June 2026"]
                    ]
                }
            },
            as_of=date(2026, 6, 9),
        )
        self.assertTrue(result["critical_window"])
        self.assertEqual(result["events"][0]["days_until"], 1)


if __name__ == "__main__":
    unittest.main()
