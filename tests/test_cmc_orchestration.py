from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts.aggregate_cmc_scanner_shards import aggregate


class CmcOrchestrationTests(unittest.TestCase):
    def test_aggregates_shards_and_reports_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(2):
                (root / f"shard-{index}.json").write_text(
                    json.dumps(
                        {
                            "assigned_count": 2,
                            "scanned_count": 1,
                            "missing_count": 1,
                            "threads": 4,
                            "candidates": [
                                {
                                    "pair": f"PAIR{index}/USDT",
                                    "score": index / 10,
                                    "data_available": True,
                                    "data_source": "test",
                                }
                            ],
                        }
                    ),
                    encoding="ascii",
                )
            result = aggregate(root, 2)
            self.assertEqual(result["eligible_count"], 4)
            self.assertEqual(result["scanned_count"], 2)
            self.assertEqual(result["orchestration"]["healthy_shards"], 2)
            self.assertEqual(result["orchestration"]["threads_per_shard"], 4)


if __name__ == "__main__":
    unittest.main()
