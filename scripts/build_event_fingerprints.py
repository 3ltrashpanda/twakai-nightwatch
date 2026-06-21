#!/usr/bin/env python3
from __future__ import annotations

import argparse
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.pipeline import EventResearchPipeline


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build event occurrences and strategy fingerprints from OHLCV data.")
    parser.add_argument("--data-dir", default="user_data/data/binanceus")
    parser.add_argument("--database-url", default="user_data/backtest_results/event_research.sqlite")
    parser.add_argument("--output-dir", default="reports/event_pipeline")
    parser.add_argument("--timeframe", default="5m")
    parser.add_argument("--pair-limit", type=int, default=None)
    parser.add_argument(
        "--pair",
        action="append",
        dest="pairs",
        default=None,
        help="Restrict routing to specific pairs. Repeat for multiple pairs.",
    )
    parser.add_argument(
        "--confirmation-file",
        default=None,
        help="Normalized JSONL news/sentiment/trending/risk observations.",
    )
    parser.add_argument(
        "--strategy-policy-file",
        default=None,
        help="Aggregate strategy ranking CSV used to veto discard/quarantine routes.",
    )
    parser.add_argument(
        "--provider",
        action="append",
        dest="providers",
        default=None,
        help="Drop-in ingestion provider. Repeat the flag to add more.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    pipeline = EventResearchPipeline(
        data_dir=Path(args.data_dir),
        database_url=args.database_url,
        output_dir=Path(args.output_dir),
        provider_names=tuple(args.providers or ["feather_ohlcv"]),
        confirmation_file=Path(args.confirmation_file) if args.confirmation_file else None,
        strategy_policy_file=Path(args.strategy_policy_file) if args.strategy_policy_file else None,
    )
    outputs = pipeline.run(
        timeframe=args.timeframe,
        pair_limit=args.pair_limit,
        pairs=set(args.pairs) if args.pairs else None,
    )
    for name, path in outputs.items():
        print(f"{name}: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
