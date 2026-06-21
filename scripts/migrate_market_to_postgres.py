#!/usr/bin/env python3
"""
Phase 2 (architecture) — migrate the hot market_structure store sqlite → postgres.

Removes the single-writer sqlite bottleneck so multiple ingestion shards can write
concurrently without lock contention (see docs/architecture-tiered-sharded.md).

This script is SAFE and standalone:
  * Reads the live sqlite read-only; never mutates it.
  * Introspects each table (columns, primary key) from sqlite and creates the
    matching postgres table + indexes, then copies all rows in batches with
    ON CONFLICT DO NOTHING (idempotent — safe to re-run / resume).
  * Verifies row counts per table at the end.

It does NOT change any application code or cut the app over to postgres — that
dialect-porting + cutover is a separate, deliberate step. Until then sqlite
remains the source of truth.

Usage:
  MARKET_DB_URL=postgresql://market_user:pass@localhost:5433/market_structure \
    bin/python scripts/migrate_market_to_postgres.py [--tables candles,...] [--batch 5000] [--verify-only]
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sqlite3
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
SQLITE_PATH = REPO_ROOT / "user_data" / "agent" / "market_structure.sqlite"

# sqlite declared-type → postgres type. Unknown/empty affinities fall back to TEXT.
TYPE_MAP = {
    "INTEGER": "BIGINT", "INT": "BIGINT", "BIGINT": "BIGINT",
    "REAL": "DOUBLE PRECISION", "FLOAT": "DOUBLE PRECISION", "DOUBLE": "DOUBLE PRECISION",
    "TEXT": "TEXT", "VARCHAR": "TEXT", "CLOB": "TEXT",
    "BLOB": "BYTEA", "NUMERIC": "NUMERIC", "BOOLEAN": "BOOLEAN",
}

ALL_TABLES = [
    "candles", "level_touches", "level_reactions", "level_fingerprints",
    "level_fingerprints_regime", "touch_summary_monthly", "reaction_summary_monthly",
    "db_maintenance_log", "market_watch_config", "pending_signals", "liquidity_zones",
]


def pg_type(sqlite_type: str) -> str:
    t = (sqlite_type or "").upper().split("(")[0].strip()
    return TYPE_MAP.get(t, "TEXT")


def sqlite_tables(conn) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )]


def table_columns(conn, table: str) -> list[dict]:
    return [
        {"name": r[1], "type": r[2], "notnull": r[3], "pk": r[5]}
        for r in conn.execute(f"PRAGMA table_info({table})")
    ]


def primary_key(cols: list[dict]) -> list[str]:
    pk = sorted([c for c in cols if c["pk"]], key=lambda c: c["pk"])
    return [c["name"] for c in pk]


def create_pg_table(pg_cur, table: str, cols: list[dict]) -> None:
    defs = []
    for c in cols:
        d = f'"{c["name"]}" {pg_type(c["type"])}'
        defs.append(d)
    pk = primary_key(cols)
    if pk:
        defs.append(f'PRIMARY KEY ({", ".join(chr(34)+p+chr(34) for p in pk)})')
    pg_cur.execute(f'CREATE TABLE IF NOT EXISTS "{table}" ({", ".join(defs)})')


def copy_table(sqlite_conn, pg_conn, table: str, cols: list[dict], batch: int) -> int:
    colnames = [c["name"] for c in cols]
    quoted = ", ".join(f'"{c}"' for c in colnames)
    placeholders = ", ".join(["%s"] * len(colnames))
    pk = primary_key(cols)
    conflict = f'ON CONFLICT ({", ".join(chr(34)+p+chr(34) for p in pk)}) DO NOTHING' if pk else ""
    insert = f'INSERT INTO "{table}" ({quoted}) VALUES ({placeholders}) {conflict}'

    src = sqlite_conn.execute(f'SELECT {quoted} FROM "{table}"')
    pg_cur = pg_conn.cursor()
    total = 0
    while True:
        rows = src.fetchmany(batch)
        if not rows:
            break
        pg_cur.executemany(insert, [tuple(r) for r in rows])
        pg_conn.commit()
        total += len(rows)
        print(f"  {table}: +{total}", end="\r", flush=True)
    print(f"  {table}: {total} rows copied        ")
    return total


def main() -> int:
    ap = argparse.ArgumentParser(description="Migrate market_structure sqlite → postgres")
    ap.add_argument("--tables", default="", help="comma list; default = all")
    ap.add_argument("--batch", type=int, default=5000)
    ap.add_argument("--verify-only", action="store_true", help="only compare row counts")
    args = ap.parse_args()

    url = os.environ.get("MARKET_DB_URL")
    if not url:
        print("ERROR: set MARKET_DB_URL=postgresql://user:pass@host:port/db", file=sys.stderr)
        return 2
    try:
        import psycopg2  # type: ignore
    except ImportError:
        print("ERROR: psycopg2 not installed", file=sys.stderr)
        return 2

    if not SQLITE_PATH.exists():
        print(f"ERROR: sqlite not found at {SQLITE_PATH}", file=sys.stderr)
        return 2

    sconn = sqlite3.connect(f"file:{SQLITE_PATH}?mode=ro", uri=True)
    available = set(sqlite_tables(sconn))
    tables = [t for t in (args.tables.split(",") if args.tables else ALL_TABLES)
              if t.strip() in available]

    pg = psycopg2.connect(url)
    print(f"Source: {SQLITE_PATH}\nTarget: {url.split('@')[-1]}\nTables: {tables}\n")

    mismatches = 0
    for table in tables:
        cols = table_columns(sconn, table)
        src_n = sconn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        if not args.verify_only:
            create_pg_table(pg.cursor(), table, cols)
            pg.commit()
            copy_table(sconn, pg, table, cols, args.batch)
        pgc = pg.cursor()
        pgc.execute(f'SELECT COUNT(*) FROM "{table}"')
        dst_n = pgc.fetchone()[0]
        status = "OK" if dst_n >= src_n else "MISMATCH"
        if dst_n < src_n:
            mismatches += 1
        print(f"[{status}] {table}: sqlite={src_n} postgres={dst_n}")

    sconn.close()
    pg.close()
    print("\nDONE" if not mismatches else f"\nDONE with {mismatches} mismatch(es)")
    return 0 if not mismatches else 1


if __name__ == "__main__":
    raise SystemExit(main())
