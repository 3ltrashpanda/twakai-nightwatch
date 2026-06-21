from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from event_pipeline.confirmation_sources.base import ConfirmationObservation
from event_pipeline.confirmation_sources.collector import SourceFailure


SCHEMA = """
CREATE TABLE IF NOT EXISTS collection_cycles (
    cycle_id TEXT PRIMARY KEY,
    started_at INTEGER NOT NULL,
    completed_at INTEGER NOT NULL,
    pair_count INTEGER NOT NULL,
    observation_count INTEGER NOT NULL,
    normalized_count INTEGER NOT NULL,
    failure_count INTEGER NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_collection_cycles_time
ON collection_cycles(started_at, completed_at);

CREATE TABLE IF NOT EXISTS confirmation_observations (
    cycle_id TEXT NOT NULL,
    ingested_at INTEGER NOT NULL,
    source TEXT NOT NULL,
    pair TEXT NOT NULL,
    observed_at INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    external_id TEXT NOT NULL,
    sentiment_score REAL NOT NULL,
    news_volume_score REAL NOT NULL,
    trending_score REAL NOT NULL,
    risk_score REAL NOT NULL,
    relevance_score REAL NOT NULL,
    novelty_score REAL NOT NULL,
    source_quality_score REAL NOT NULL,
    metadata_json TEXT NOT NULL,
    PRIMARY KEY (cycle_id, source, pair, event_type, external_id)
);

CREATE INDEX IF NOT EXISTS idx_confirmation_observations_pair_time
ON confirmation_observations(pair, ingested_at);

CREATE TABLE IF NOT EXISTS confirmation_snapshots (
    cycle_id TEXT NOT NULL,
    ingested_at INTEGER NOT NULL,
    pair TEXT NOT NULL,
    observed_at INTEGER NOT NULL,
    sentiment_score REAL NOT NULL,
    news_volume_score REAL NOT NULL,
    trending_score REAL NOT NULL,
    risk_score REAL NOT NULL,
    source_count INTEGER NOT NULL,
    relevance_score REAL NOT NULL,
    novelty_score REAL NOT NULL,
    source_quality_score REAL NOT NULL,
    PRIMARY KEY (cycle_id, pair)
);

CREATE INDEX IF NOT EXISTS idx_confirmation_snapshots_pair_time
ON confirmation_snapshots(pair, ingested_at);

CREATE TABLE IF NOT EXISTS confirmation_failures (
    cycle_id TEXT NOT NULL,
    ingested_at INTEGER NOT NULL,
    source TEXT NOT NULL,
    pair TEXT,
    error TEXT NOT NULL
);
"""


class ConfirmationHistoryStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as connection:
            connection.executescript(SCHEMA)

    def append_cycle(
        self,
        *,
        cycle_id: str,
        started_at: int,
        completed_at: int,
        pairs: list[str],
        observations: list[ConfirmationObservation],
        snapshots: list[dict],
        failures: list[SourceFailure],
    ) -> None:
        observation_rows = [
            (
                cycle_id,
                completed_at,
                row.source,
                row.pair,
                int(row.timestamp),
                row.event_type,
                row.external_id,
                float(row.sentiment_score),
                float(row.news_volume_score),
                float(row.trending_score),
                float(row.risk_score),
                float(row.relevance_score),
                float(row.novelty_score),
                float(row.source_quality_score),
                json.dumps(row.metadata, separators=(",", ":"), sort_keys=True),
            )
            for row in observations
        ]
        snapshot_rows = [
            (
                cycle_id,
                completed_at,
                row["pair"],
                int(row["timestamp"]),
                float(row["sentiment_score"]),
                float(row["news_volume_score"]),
                float(row["trending_score"]),
                float(row["risk_score"]),
                int(row["source_count"]),
                float(row.get("relevance_score", 1.0)),
                float(row.get("novelty_score", 0.0)),
                float(row.get("source_quality_score", 1.0)),
            )
            for row in snapshots
        ]
        failure_rows = [
            (cycle_id, completed_at, row.source, row.pair, row.error)
            for row in failures
        ]
        with sqlite3.connect(self.path) as connection:
            existing = connection.execute(
                """
                SELECT cycle_id FROM collection_cycles
                WHERE started_at = ? AND completed_at = ?
                """,
                (started_at, completed_at),
            ).fetchone()
            if existing:
                return
            connection.execute(
                """
                INSERT OR IGNORE INTO collection_cycles
                (cycle_id, started_at, completed_at, pair_count, observation_count,
                 normalized_count, failure_count)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cycle_id,
                    started_at,
                    completed_at,
                    len(pairs),
                    len(observations),
                    len(snapshots),
                    len(failures),
                ),
            )
            connection.executemany(
                """
                INSERT OR IGNORE INTO confirmation_observations
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                observation_rows,
            )
            connection.executemany(
                """
                INSERT OR IGNORE INTO confirmation_snapshots
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                snapshot_rows,
            )
            connection.executemany(
                """
                INSERT INTO confirmation_failures
                VALUES (?, ?, ?, ?, ?)
                """,
                failure_rows,
            )
