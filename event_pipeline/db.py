from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
import sqlite3
from urllib.parse import urlparse

import pandas as pd


SCHEMA_SQL = {
    "event_occurrences": """
        CREATE TABLE IF NOT EXISTS event_occurrences (
            pair TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            timestamp BIGINT NOT NULL,
            event_name TEXT NOT NULL,
            trend_regime TEXT NOT NULL,
            volatility_regime TEXT NOT NULL,
            volume_regime TEXT NOT NULL,
            cycle_phase TEXT NOT NULL,
            cycle_context TEXT NOT NULL,
            trending_identifier TEXT NOT NULL,
            regression_trend TEXT NOT NULL,
            harmonic_pattern TEXT NOT NULL,
            harmonic_context TEXT NOT NULL,
            close DOUBLE PRECISION NOT NULL,
            strength DOUBLE PRECISION NOT NULL,
            rel_volume DOUBLE PRECISION NOT NULL,
            rsi DOUBLE PRECISION NOT NULL,
            adx DOUBLE PRECISION NOT NULL,
            forward_return_3 DOUBLE PRECISION NOT NULL,
            forward_return_12 DOUBLE PRECISION NOT NULL,
            forward_return_24 DOUBLE PRECISION NOT NULL,
            mfe_12 DOUBLE PRECISION NOT NULL,
            mae_12 DOUBLE PRECISION NOT NULL
        )
    """,
    "pair_event_fingerprints": """
        CREATE TABLE IF NOT EXISTS pair_event_fingerprints (
            pair TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            event_name TEXT NOT NULL,
            occurrences BIGINT NOT NULL,
            score DOUBLE PRECISION NOT NULL,
            winrate_12 DOUBLE PRECISION NOT NULL,
            avg_forward_return_3 DOUBLE PRECISION NOT NULL,
            avg_forward_return_12 DOUBLE PRECISION NOT NULL,
            avg_forward_return_24 DOUBLE PRECISION NOT NULL,
            avg_mfe_12 DOUBLE PRECISION NOT NULL,
            avg_mae_12 DOUBLE PRECISION NOT NULL,
            avg_strength DOUBLE PRECISION NOT NULL,
            last_timestamp BIGINT NOT NULL
        )
    """,
    "regime_event_fingerprints": """
        CREATE TABLE IF NOT EXISTS regime_event_fingerprints (
            pair TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            event_name TEXT NOT NULL,
            trend_regime TEXT NOT NULL,
            volatility_regime TEXT NOT NULL,
            volume_regime TEXT NOT NULL,
            cycle_phase TEXT NOT NULL,
            cycle_context TEXT NOT NULL,
            trending_identifier TEXT NOT NULL,
            regression_trend TEXT NOT NULL,
            harmonic_pattern TEXT NOT NULL,
            harmonic_context TEXT NOT NULL,
            occurrences BIGINT NOT NULL,
            score DOUBLE PRECISION NOT NULL,
            winrate_12 DOUBLE PRECISION NOT NULL,
            avg_forward_return_3 DOUBLE PRECISION NOT NULL,
            avg_forward_return_12 DOUBLE PRECISION NOT NULL,
            avg_forward_return_24 DOUBLE PRECISION NOT NULL,
            avg_mfe_12 DOUBLE PRECISION NOT NULL,
            avg_mae_12 DOUBLE PRECISION NOT NULL,
            avg_strength DOUBLE PRECISION NOT NULL,
            last_timestamp BIGINT NOT NULL
        )
    """,
    "strategy_fingerprints": """
        CREATE TABLE IF NOT EXISTS strategy_fingerprints (
            strategy_name TEXT NOT NULL,
            pair TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            supporting_events BIGINT NOT NULL,
            weighted_score DOUBLE PRECISION NOT NULL
        )
    """,
    "strategy_regime_fingerprints": """
        CREATE TABLE IF NOT EXISTS strategy_regime_fingerprints (
            strategy_name TEXT NOT NULL,
            pair TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            trend_regime TEXT NOT NULL,
            volatility_regime TEXT NOT NULL,
            volume_regime TEXT NOT NULL,
            cycle_phase TEXT NOT NULL,
            cycle_context TEXT NOT NULL,
            trending_identifier TEXT NOT NULL,
            regression_trend TEXT NOT NULL,
            harmonic_pattern TEXT NOT NULL,
            harmonic_context TEXT NOT NULL,
            supporting_events BIGINT NOT NULL,
            weighted_score DOUBLE PRECISION NOT NULL,
            total_occurrences BIGINT NOT NULL
        )
    """,
    "current_strategy_map": """
        CREATE TABLE IF NOT EXISTS current_strategy_map (
            strategy_name TEXT NOT NULL,
            pair TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            active_events BIGINT NOT NULL,
            supporting_events BIGINT NOT NULL,
            live_score DOUBLE PRECISION NOT NULL
        )
    """,
    "market_confirmations": """
        CREATE TABLE IF NOT EXISTS market_confirmations (
            pair TEXT NOT NULL,
            timestamp BIGINT NOT NULL,
            sentiment_score DOUBLE PRECISION NOT NULL,
            news_volume_score DOUBLE PRECISION NOT NULL,
            trending_score DOUBLE PRECISION NOT NULL,
            risk_score DOUBLE PRECISION NOT NULL,
            source_count BIGINT NOT NULL,
            relevance_score DOUBLE PRECISION NOT NULL,
            novelty_score DOUBLE PRECISION NOT NULL,
            source_quality_score DOUBLE PRECISION NOT NULL,
            freshness_score DOUBLE PRECISION NOT NULL
        )
    """,
    "routed_strategy_map": """
        CREATE TABLE IF NOT EXISTS routed_strategy_map (
            strategy_name TEXT NOT NULL,
            pair TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            route_action TEXT NOT NULL,
            route_reason TEXT NOT NULL,
            context_score DOUBLE PRECISION NOT NULL,
            live_event_score DOUBLE PRECISION NOT NULL,
            confirmation_score DOUBLE PRECISION NOT NULL,
            final_score DOUBLE PRECISION NOT NULL,
            context_occurrences BIGINT NOT NULL,
            active_events BIGINT NOT NULL,
            supporting_events BIGINT NOT NULL,
            cycle_context TEXT NOT NULL,
            trending_identifier TEXT NOT NULL,
            regression_trend TEXT NOT NULL,
            harmonic_context TEXT NOT NULL
        )
    """,
}


class StorageBackend(ABC):
    @abstractmethod
    def replace_table(self, table_name: str, frame: pd.DataFrame) -> None:
        raise NotImplementedError


class SQLiteBackend(StorageBackend):
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        for ddl in SCHEMA_SQL.values():
            self.conn.execute(ddl)
        self.conn.commit()

    def replace_table(self, table_name: str, frame: pd.DataFrame) -> None:
        with self.conn:
            frame.to_sql(table_name, self.conn, if_exists="replace", index=False)


class PostgresBackend(StorageBackend):
    def __init__(self, database_url: str) -> None:
        try:
            import psycopg
        except ImportError as exc:
            raise RuntimeError(
                "Postgres backend requested but psycopg is not installed. "
                "Use the custom Docker image for the research pipeline."
            ) from exc
        self.psycopg = psycopg
        self.database_url = database_url
        with self.psycopg.connect(self.database_url) as conn:
            with conn.cursor() as cur:
                for ddl in SCHEMA_SQL.values():
                    cur.execute(ddl)
            conn.commit()

    def replace_table(self, table_name: str, frame: pd.DataFrame) -> None:
        records = frame.to_dict(orient="records")
        with self.psycopg.connect(self.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(f"DELETE FROM {table_name}")
                if records:
                    columns = list(records[0].keys())
                    placeholders = ", ".join(["%s"] * len(columns))
                    column_list = ", ".join(columns)
                    values = [tuple(record[column] for column in columns) for record in records]
                    cur.executemany(
                        f"INSERT INTO {table_name} ({column_list}) VALUES ({placeholders})",
                        values,
                    )
            conn.commit()


def build_storage_backend(database_url: str) -> StorageBackend:
    parsed = urlparse(database_url)
    if parsed.scheme in ("", "sqlite"):
        if parsed.scheme == "sqlite":
            path = Path(parsed.path)
        else:
            path = Path(database_url)
        return SQLiteBackend(path=path)
    if parsed.scheme in ("postgres", "postgresql"):
        return PostgresBackend(database_url=database_url)
    raise ValueError(f"unsupported database url: {database_url}")
