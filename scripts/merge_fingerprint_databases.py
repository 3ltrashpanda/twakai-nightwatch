#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
from pathlib import Path
import sqlite3


TABLES = (
    "indicator_reaction_rankings",
    "strategy_reaction_rankings",
    "pair_lead_lag_rankings",
    "live_fingerprint_lookup",
    "research_metadata",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Merge timeframe fingerprint databases.")
    parser.add_argument("--input", action="append", dest="inputs", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path)
    return parser.parse_args()


def table_exists(conn: sqlite3.Connection, alias: str, table: str) -> bool:
    row = conn.execute(
        f"SELECT 1 FROM {alias}.sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def export_csv(conn: sqlite3.Connection, table: str, path: Path) -> None:
    cursor = conn.execute(f'SELECT * FROM "{table}"')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(column[0] for column in cursor.description)
        writer.writerows(cursor)


def main() -> int:
    args = parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.unlink(missing_ok=True)
    with sqlite3.connect(args.output) as conn:
        aliases = []
        for index, path in enumerate(args.inputs):
            alias = f"source_{index}"
            conn.execute(f"ATTACH DATABASE ? AS {alias}", (str(path),))
            aliases.append(alias)
        for table in TABLES:
            sources = [alias for alias in aliases if table_exists(conn, alias, table)]
            if not sources:
                continue
            union_query = " UNION ALL ".join(
                f'SELECT * FROM {alias}."{table}"' for alias in sources
            )
            conn.execute(f'CREATE TABLE "{table}" AS {union_query}')
        conn.commit()
        if args.output_dir:
            for table in TABLES:
                row = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone()
                if row:
                    export_csv(conn, table, args.output_dir / f"{table}.csv")
    print(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
