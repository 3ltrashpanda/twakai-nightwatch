#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.confirmation_history import ConfirmationHistoryStore
from event_pipeline.confirmation_sources.aggregator import ConfirmationAggregator
from event_pipeline.confirmation_sources.base import ConfirmationObservation


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Backfill point-in-time confirmation cycles.")
    parser.add_argument("--input", default="user_data/signals/observations.jsonl")
    parser.add_argument("--history-db", default="user_data/signals/confirmation_history.sqlite")
    parser.add_argument("--cycle-gap-seconds", type=int, default=120)
    return parser.parse_args()


def load_cycles(path: Path, gap_seconds: int) -> list[list[ConfirmationObservation]]:
    rows = [
        ConfirmationObservation(**json.loads(line))
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    rows.sort(key=lambda row: row.timestamp)
    cycles: list[list[ConfirmationObservation]] = []
    for row in rows:
        if not cycles or row.timestamp - cycles[-1][-1].timestamp > gap_seconds:
            cycles.append([])
        cycles[-1].append(row)
    return cycles


def main() -> int:
    args = parse_args()
    store = ConfirmationHistoryStore(Path(args.history_db))
    cycles = load_cycles(Path(args.input), args.cycle_gap_seconds)
    for rows in cycles:
        started_at = min(row.timestamp for row in rows)
        completed_at = max(row.timestamp for row in rows)
        snapshots = ConfirmationAggregator().aggregate(rows, as_of_timestamp=completed_at)
        pairs = sorted({row.pair for row in rows})
        store.append_cycle(
            cycle_id=f"backfill-{started_at}-{completed_at}",
            started_at=started_at,
            completed_at=completed_at,
            pairs=pairs,
            observations=rows,
            snapshots=snapshots,
            failures=[],
        )
    print(f"cycles={len(cycles)} observations={sum(len(rows) for rows in cycles)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
