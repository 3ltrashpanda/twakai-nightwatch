from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from event_pipeline.router_profiles import active_profile, load_router_profiles


class RouterProfileTests(unittest.TestCase):
    def test_loads_current_router_profiles(self):
        payload = load_router_profiles(Path("user_data/signals/router_profiles.json"))
        profile = active_profile(payload)
        self.assertEqual(profile["profile_name"], "paper_precision_reclaim_v1")
        self.assertEqual(payload["execution_boundary"]["default_mode"], "paper")
        self.assertTrue(payload["execution_boundary"]["freqtrade_live_orders_disabled"])
        self.assertEqual(payload["execution_boundary"]["live_order_signer"], "twak")

    def test_rejects_profile_that_allows_freqtrade_live_orders(self):
        source = Path("user_data/signals/router_profiles.json")
        payload = json.loads(source.read_text(encoding="utf-8"))
        payload["execution_boundary"]["freqtrade_live_orders_disabled"] = False
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profiles.json"
            path.write_text(json.dumps(payload), encoding="ascii")
            with self.assertRaisesRegex(ValueError, "freqtrade_live_orders_disabled"):
                load_router_profiles(path)

    def test_rejects_unknown_pair_profile_reference(self):
        source = Path("user_data/signals/router_profiles.json")
        payload = json.loads(source.read_text(encoding="utf-8"))
        payload["pair_policy"]["pairs"]["BTC/USDT"]["preferred_profile"] = "missing"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profiles.json"
            path.write_text(json.dumps(payload), encoding="ascii")
            with self.assertRaisesRegex(ValueError, "unknown profile"):
                load_router_profiles(path)


if __name__ == "__main__":
    unittest.main()
