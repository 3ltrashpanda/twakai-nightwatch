from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from event_pipeline.snapshot_history import SignalSnapshotHistory


class SignalSnapshotHistoryTests(unittest.TestCase):
    def test_ingestion_is_idempotent_and_retains_changed_state(self):
        with tempfile.TemporaryDirectory() as directory:
            history = SignalSnapshotHistory(Path(directory) / "history.sqlite")
            document = {
                "generated_at": 100,
                "candidates": [{"pair": "BTC/USDT", "score": 0.1}],
            }
            first = history.ingest_document(
                source="cmc_scanner",
                document=document,
                rows_key="candidates",
                entity_key="pair",
                ingested_at=110,
            )
            duplicate = history.ingest_document(
                source="cmc_scanner",
                document=document,
                rows_key="candidates",
                entity_key="pair",
                ingested_at=120,
            )
            document["candidates"][0]["score"] = 0.2
            changed = history.ingest_document(
                source="cmc_scanner",
                document=document,
                rows_key="candidates",
                entity_key="pair",
                ingested_at=130,
            )
            self.assertEqual(first["inserted_count"], 1)
            self.assertEqual(duplicate["inserted_count"], 0)
            self.assertEqual(changed["inserted_count"], 1)
            self.assertEqual(history.counts(), {"cmc_scanner": 2})

    def test_invalid_rows_collection_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            history = SignalSnapshotHistory(Path(directory) / "history.sqlite")
            with self.assertRaisesRegex(ValueError, "must be a list"):
                history.ingest_document(
                    source="key_levels",
                    document={"pairs": {}},
                    rows_key="pairs",
                    entity_key="pair",
                )

    def test_timestamp_only_changes_do_not_duplicate_state(self):
        with tempfile.TemporaryDirectory() as directory:
            history = SignalSnapshotHistory(Path(directory) / "history.sqlite")
            first = {
                "generated_at": 100,
                "pairs": [
                    {
                        "pair": "BTC/USDT",
                        "market_data_at": 90,
                        "level_count": 3,
                    }
                ],
            }
            second = {
                "generated_at": 200,
                "pairs": [
                    {
                        "pair": "BTC/USDT",
                        "market_data_at": 190,
                        "level_count": 3,
                    }
                ],
            }
            history.ingest_document(
                source="key_levels",
                document=first,
                rows_key="pairs",
                entity_key="pair",
            )
            result = history.ingest_document(
                source="key_levels",
                document=second,
                rows_key="pairs",
                entity_key="pair",
            )
            self.assertEqual(result["inserted_count"], 0)
            self.assertEqual(history.counts(), {"key_levels": 1})


if __name__ == "__main__":
    unittest.main()
