from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts.check_signal_freshness import check_status


class SignalFreshnessTests(unittest.TestCase):
    def test_fresh_route_and_confirmations_are_healthy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            route_file = root / "route.json"
            confirmation_file = root / "confirmations.jsonl"
            route_file.write_text(
                json.dumps({"generated_at": 990, "market_data_at": 980}),
                encoding="ascii",
            )
            confirmation_file.write_text(
                json.dumps({"timestamp": 970}) + "\n",
                encoding="ascii",
            )
            status, failures = check_status(
                route_file=route_file,
                confirmation_file=confirmation_file,
                route_max_age=60,
                market_max_age=60,
                confirmation_max_age=60,
                now=1000,
            )
        self.assertTrue(status["healthy"])
        self.assertEqual(failures, [])

    def test_stale_inputs_report_each_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            route_file = root / "route.json"
            confirmation_file = root / "confirmations.jsonl"
            route_file.write_text(
                json.dumps({"generated_at": 800, "market_data_at": 700}),
                encoding="ascii",
            )
            confirmation_file.write_text(
                json.dumps({"timestamp": 600}) + "\n",
                encoding="ascii",
            )
            status, failures = check_status(
                route_file=route_file,
                confirmation_file=confirmation_file,
                route_max_age=60,
                market_max_age=60,
                confirmation_max_age=60,
                now=1000,
            )
        self.assertFalse(status["healthy"])
        self.assertEqual(
            failures,
            [
                "route_snapshot_stale",
                "market_data_stale",
                "confirmation_stale",
            ],
        )

    def test_missing_files_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            status, failures = check_status(
                route_file=root / "missing-route.json",
                confirmation_file=root / "missing-confirmations.jsonl",
                route_max_age=60,
                market_max_age=60,
                confirmation_max_age=60,
                now=1000,
            )
        self.assertFalse(status["healthy"])
        self.assertEqual(
            failures,
            [
                "route_unreadable:FileNotFoundError",
                "confirmation_unreadable:FileNotFoundError",
            ],
        )


if __name__ == "__main__":
    unittest.main()
