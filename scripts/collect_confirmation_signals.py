#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.confirmation_sources.aggregator import ConfirmationAggregator
from event_pipeline.confirmation_sources.collector import ConfirmationCollector
from event_pipeline.confirmation_sources.factory import build_sources
from event_pipeline.confirmation_history import ConfirmationHistoryStore


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Collect and normalize strategy confirmation signals.")
    parser.add_argument("--config", default="user_data/signals/sources.json")
    parser.add_argument("--data-dir", default="user_data/data/binanceus")
    parser.add_argument("--output", default="user_data/signals/confirmations.jsonl")
    parser.add_argument("--raw-output", default="user_data/signals/observations.jsonl")
    parser.add_argument("--failure-output", default="user_data/signals/source_failures.json")
    parser.add_argument("--health-output", default="user_data/signals/source_health.json")
    parser.add_argument("--history-db", default="user_data/signals/confirmation_history.sqlite")
    parser.add_argument("--pair", action="append", dest="pairs", default=None)
    return parser.parse_args()


def expand_environment(value):
    if isinstance(value, dict):
        return {key: expand_environment(item) for key, item in value.items()}
    if isinstance(value, list):
        return [expand_environment(item) for item in value]
    if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
        return os.environ.get(value[2:-1], "")
    return value


def discover_pairs(data_dir: Path, timeframe: str = "5m") -> list[str]:
    suffix = f"-{timeframe}.feather"
    return sorted(
        path.name.removesuffix(suffix).replace("_", "/", 1)
        for path in data_dir.glob(f"*{suffix}")
    )


def write_jsonl(path: Path, rows: list[dict], append: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if append:
        with path.open("a", encoding="ascii") as handle:
            for row in rows:
                handle.write(json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n")
        return
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="ascii",
        dir=path.parent,
        prefix=f".{path.name}.",
        delete=False,
    ) as handle:
        temporary_path = Path(handle.name)
        for row in rows:
            handle.write(json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    temporary_path.replace(path)


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="ascii",
        dir=path.parent,
        prefix=f".{path.name}.",
        delete=False,
    ) as handle:
        temporary_path = Path(handle.name)
        json.dump(value, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    temporary_path.replace(path)


def main() -> int:
    started_at = int(time.time())
    args = parse_args()
    config = expand_environment(json.loads(Path(args.config).read_text(encoding="utf-8")))
    data_dir = Path(args.data_dir)
    pairs = args.pairs or config.get("pairs") or discover_pairs(data_dir)
    sources = build_sources(config, data_dir)
    observations, failures = ConfirmationCollector(sources).collect(pairs)
    normalized = ConfirmationAggregator(
        max_age_seconds=int(config.get("max_age_seconds", 6 * 60 * 60))
    ).aggregate(observations)

    write_jsonl(Path(args.raw_output), [row.to_dict() for row in observations], append=True)
    write_jsonl(Path(args.output), normalized)
    failure_path = Path(args.failure_output)
    write_json(failure_path, [failure.__dict__ for failure in failures])
    source_counts: dict[str, int] = {}
    for observation in observations:
        source_counts[observation.source] = source_counts.get(observation.source, 0) + 1
    expected_sources = [source.source_name for source in sources]
    missing_sources = [
        source_name
        for source_name in expected_sources
        if source_counts.get(source_name, 0) == 0
    ]
    required_sources = set(config.get("required_sources", expected_sources))
    missing_required_sources = [
        source_name for source_name in missing_sources if source_name in required_sources
    ]
    blocking_failed_sources = sorted(
        {
            failure.source
            for failure in failures
            if failure.source in required_sources
            and source_counts.get(failure.source, 0) == 0
        }
    )
    newest_timestamp = max(
        (int(row.get("timestamp", 0)) for row in normalized),
        default=0,
    )
    completed_at = int(time.time())
    cycle_id = f"{started_at}-{completed_at}"
    ConfirmationHistoryStore(Path(args.history_db)).append_cycle(
        cycle_id=cycle_id,
        started_at=started_at,
        completed_at=completed_at,
        pairs=pairs,
        observations=observations,
        snapshots=normalized,
        failures=failures,
    )
    health = {
        "cycle_id": cycle_id,
        "status": (
            "ok"
            if (
                normalized
                and len(normalized) == len(pairs)
                and not missing_required_sources
                and not blocking_failed_sources
            )
            else "degraded"
        ),
        "started_at": started_at,
        "completed_at": completed_at,
        "duration_seconds": completed_at - started_at,
        "pair_count": len(pairs),
        "normalized_pair_count": len(normalized),
        "expected_sources": expected_sources,
        "source_observation_counts": source_counts,
        "missing_sources": missing_sources,
        "missing_required_sources": missing_required_sources,
        "failed_sources": sorted({failure.source for failure in failures}),
        "blocking_failed_sources": blocking_failed_sources,
        "failure_count": len(failures),
        "newest_confirmation_timestamp": newest_timestamp,
        "confirmation_age_seconds": completed_at - newest_timestamp if newest_timestamp else None,
    }
    write_json(Path(args.health_output), health)

    print(f"pairs={len(pairs)} sources={len(sources)} observations={len(observations)}")
    print(f"normalized={len(normalized)} failures={len(failures)}")
    for failure in failures:
        print(f"source_failure={failure.source}: {failure.error}")
    return 0 if normalized else 2


if __name__ == "__main__":
    raise SystemExit(main())
