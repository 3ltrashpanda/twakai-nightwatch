#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.confirmation_replay import align_snapshots_to_candles


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Replay point-in-time confirmation snapshots.")
    parser.add_argument("--history-db", default="user_data/signals/confirmation_history.sqlite")
    parser.add_argument("--data-dir", default="user_data/data/binanceus")
    parser.add_argument("--output-dir", default="reports/confirmation_replay")
    parser.add_argument("--pair", action="append", dest="pairs", required=True)
    parser.add_argument("--max-age-seconds", type=int, default=21600)
    return parser.parse_args()


def load_snapshots(path: Path, pair: str) -> pd.DataFrame:
    with sqlite3.connect(path) as connection:
        return pd.read_sql_query(
            """
            SELECT ingested_at, observed_at, sentiment_score, news_volume_score,
                   trending_score, risk_score, source_count, relevance_score,
                   novelty_score, source_quality_score
            FROM confirmation_snapshots
            WHERE pair = ?
            ORDER BY ingested_at
            """,
            connection,
            params=(pair,),
        )


def load_candles(data_dir: Path, pair: str) -> pd.DataFrame:
    path = data_dir / f"{pair.replace('/', '_')}-5m.feather"
    frame = pd.read_feather(path)
    frame["candle_timestamp"] = pd.to_datetime(frame["date"], utc=True).map(
        lambda value: int(value.timestamp())
    )
    close = frame["close"].astype(float)
    frame["forward_return_3"] = close.shift(-3) / close - 1.0
    frame["forward_return_12"] = close.shift(-12) / close - 1.0
    return frame[
        ["date", "candle_timestamp", "close", "forward_return_3", "forward_return_12"]
    ]


def main() -> int:
    args = parse_args()
    history_db = Path(args.history_db)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    summaries = []
    for pair in args.pairs:
        snapshots = load_snapshots(history_db, pair)
        candles = load_candles(Path(args.data_dir), pair)
        replay = align_snapshots_to_candles(
            candles,
            snapshots,
            max_age_seconds=args.max_age_seconds,
        )
        replay = replay.dropna(subset=["forward_return_3", "forward_return_12"]).copy()
        output_path = output_dir / f"{pair.replace('/', '_')}.csv"
        replay.to_csv(output_path, index=False)
        summaries.append(
            {
                "pair": pair,
                "snapshot_count": int(len(snapshots)),
                "matched_candles": int(len(replay)),
                "first_candle_timestamp": (
                    int(replay["candle_timestamp"].min()) if not replay.empty else None
                ),
                "last_candle_timestamp": (
                    int(replay["candle_timestamp"].max()) if not replay.empty else None
                ),
                "lookahead_violations": int(replay["lookahead_violation"].sum()),
                "average_confirmation_score": (
                    float(replay["confirmation_score"].mean()) if not replay.empty else None
                ),
                "average_forward_return_3": (
                    float(replay["forward_return_3"].mean()) if not replay.empty else None
                ),
                "average_forward_return_12": (
                    float(replay["forward_return_12"].mean()) if not replay.empty else None
                ),
                "output": str(output_path),
            }
        )
    summary = {
        "status": (
            "ok"
            if summaries
            and all(row["lookahead_violations"] == 0 for row in summaries)
            else "failed"
        ),
        "pairs": summaries,
    }
    summary_path = output_dir / "summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="ascii")
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if summary["status"] == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
