#!/usr/bin/env python3
from __future__ import annotations

import argparse
import bisect
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from microstructure.evaluation import summarize_labels


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--windows", type=Path, required=True)
    parser.add_argument("--horizon-seconds", type=int, default=30)
    parser.add_argument("--output", type=Path)
    return parser.parse_args()


def read_jsonl(path: Path) -> list[dict]:
    with path.open(encoding="ascii") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def midpoint(raw_row: dict) -> float:
    bids = raw_row["book"]["bids"]
    asks = raw_row["book"]["asks"]
    return (float(bids[0][0]) + float(asks[0][0])) / 2.0


def main() -> int:
    args = parse_args()
    raw = read_jsonl(args.raw)
    windows = read_jsonl(args.windows)
    timestamps = [int(row["book"]["timestamp_ms"]) for row in raw]
    mids = [midpoint(row) for row in raw]
    labels = []
    horizon_ms = args.horizon_seconds * 1000
    for window in windows:
        end_ms = int(window["ended_at_ms"])
        start_index = bisect.bisect_left(timestamps, end_ms)
        future_index = bisect.bisect_left(timestamps, end_ms + horizon_ms)
        if start_index >= len(mids) or future_index >= len(mids):
            continue
        labels.append(
            {
                **window,
                "horizon_seconds": args.horizon_seconds,
                "forward_return_bps": (
                    mids[future_index] / mids[start_index] - 1.0
                )
                * 10_000.0,
            }
        )
    summary = summarize_labels(labels)
    payload = {"summary": summary, "labels": labels}
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="ascii")
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
