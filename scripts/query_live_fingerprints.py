#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Query persisted live fingerprint research.")
    parser.add_argument(
        "--database",
        type=Path,
        default=Path("user_data/backtest_results/live_fingerprint_research.sqlite"),
    )
    parser.add_argument("--pair", required=True, help="Pair such as ETH/USDT.")
    parser.add_argument("--timeframe")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--format", choices=("json", "table"), default="json")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    clauses = ["pair = ?"]
    parameters: list[object] = [args.pair.upper()]
    if args.timeframe:
        clauses.append("timeframe = ?")
        parameters.append(args.timeframe)
    parameters.append(args.limit)
    query = f"""
        SELECT pair, timeframe, strategy_name, reaction_label, rank_score,
               weighted_score, avg_winrate_12, total_occurrences,
               trend_regime, volatility_regime, volume_regime, cycle_phase,
               top_indicator_events, top_leaders
        FROM live_fingerprint_lookup
        WHERE {' AND '.join(clauses)}
        ORDER BY timeframe, rank_score DESC
        LIMIT ?
    """
    with sqlite3.connect(args.database) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(row) for row in conn.execute(query, parameters)]
    if args.format == "json":
        print(json.dumps(rows, indent=2, sort_keys=True))
        return 0
    if not rows:
        print("no rows")
        return 0
    columns = list(rows[0])
    widths = {
        column: max(len(column), *(len(str(row[column])) for row in rows))
        for column in columns
    }
    print("  ".join(column.ljust(widths[column]) for column in columns))
    print("  ".join("-" * widths[column] for column in columns))
    for row in rows:
        print("  ".join(str(row[column]).ljust(widths[column]) for column in columns))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
