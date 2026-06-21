from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlparse


SCHEMA = """
CREATE TABLE IF NOT EXISTS signal_snapshots (
    source TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    observed_at INTEGER NOT NULL,
    ingested_at INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (source, entity_key, content_hash)
);

CREATE INDEX IF NOT EXISTS idx_signal_snapshots_source_time
ON signal_snapshots(source, ingested_at);

CREATE INDEX IF NOT EXISTS idx_signal_snapshots_entity_time
ON signal_snapshots(entity_key, ingested_at);
"""


class SignalSnapshotHistory:
    def __init__(self, database: Path | str) -> None:
        self.database = database
        parsed = urlparse(str(database))
        self.backend = (
            "postgres"
            if parsed.scheme in {"postgres", "postgresql"}
            else "sqlite"
        )
        if self.backend == "sqlite":
            self.path = Path(database)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path)
            try:
                connection.executescript(SCHEMA)
                connection.commit()
            finally:
                connection.close()
            return
        try:
            import psycopg
        except ImportError as error:
            raise RuntimeError(
                "Postgres snapshot history requires psycopg"
            ) from error
        self.psycopg = psycopg
        with self.psycopg.connect(str(database)) as connection:
            with connection.cursor() as cursor:
                cursor.execute(SCHEMA)

    def ingest_document(
        self,
        *,
        source: str,
        document: dict,
        rows_key: str,
        entity_key: str,
        ingested_at: int | None = None,
    ) -> dict:
        ingested_at = int(ingested_at or time.time())
        observed_at = int(document.get("generated_at", ingested_at))
        rows = document.get(rows_key, [])
        if not isinstance(rows, list):
            raise ValueError(f"{source} {rows_key} must be a list")
        inserted = 0
        records = []
        for row in rows:
            if not isinstance(row, dict) or not row.get(entity_key):
                continue
            content = {
                key: value
                for key, value in row.items()
                if key not in {"generated_at", "market_data_at"}
            }
            canonical = json.dumps(
                row,
                separators=(",", ":"),
                sort_keys=True,
                ensure_ascii=True,
            )
            content_canonical = json.dumps(
                content,
                separators=(",", ":"),
                sort_keys=True,
                ensure_ascii=True,
            )
            records.append(
                (
                    source,
                    str(row[entity_key]),
                    int(row.get("generated_at", observed_at)),
                    ingested_at,
                    hashlib.sha256(content_canonical.encode("ascii")).hexdigest(),
                    canonical,
                )
            )
        if self.backend == "sqlite":
            connection = sqlite3.connect(self.path)
            try:
                for record in records:
                    cursor = connection.execute(
                        """
                        INSERT OR IGNORE INTO signal_snapshots
                        (source, entity_key, observed_at, ingested_at,
                         content_hash, payload_json)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        record,
                    )
                    inserted += cursor.rowcount
                connection.commit()
            finally:
                connection.close()
        else:
            with self.psycopg.connect(str(self.database)) as connection:
                with connection.cursor() as cursor:
                    for record in records:
                        cursor.execute(
                            """
                            INSERT INTO signal_snapshots
                            (source, entity_key, observed_at, ingested_at,
                             content_hash, payload_json)
                            VALUES (%s, %s, %s, %s, %s, %s)
                            ON CONFLICT DO NOTHING
                            """,
                            record,
                        )
                        inserted += cursor.rowcount
        return {
            "source": source,
            "observed_at": observed_at,
            "row_count": len(rows),
            "inserted_count": inserted,
        }

    def counts(self) -> dict[str, int]:
        query = """
            SELECT source, COUNT(*) FROM signal_snapshots
            GROUP BY source ORDER BY source
        """
        if self.backend == "sqlite":
            connection = sqlite3.connect(self.path)
            try:
                return {source: count for source, count in connection.execute(query)}
            finally:
                connection.close()
        with self.psycopg.connect(str(self.database)) as connection:
            with connection.cursor() as cursor:
                cursor.execute(query)
                return {source: count for source, count in cursor.fetchall()}
