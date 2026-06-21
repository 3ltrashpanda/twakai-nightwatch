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

from event_pipeline.snapshot_history import SignalSnapshotHistory


SOURCES = (
    (
        "asset_registry",
        Path("user_data/signals/asset_registry.json"),
        "assets",
        "symbol",
    ),
    (
        "cmc_scanner",
        Path("user_data/signals/cmc_skills/all_pairs_scanner.json"),
        "candidates",
        "pair",
    ),
    (
        "key_levels",
        Path("user_data/signals/key_levels.json"),
        "pairs",
        "pair",
    ),
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Archive current signal snapshots into point-in-time history."
    )
    parser.add_argument(
        "--database",
        default=os.environ.get(
            "SNAPSHOT_DATABASE_URL",
            "user_data/signals/signal_snapshot_history.sqlite",
        ),
    )
    parser.add_argument(
        "--health-output",
        type=Path,
        default=Path("user_data/signals/snapshot_ingestion_health.json"),
    )
    return parser.parse_args()


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="ascii",
        dir=path.parent,
        prefix=f".{path.name}.",
        delete=False,
    ) as handle:
        temporary = Path(handle.name)
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
    temporary.replace(path)


def main() -> int:
    args = parse_args()
    ingested_at = int(time.time())
    history = SignalSnapshotHistory(args.database)
    results = []
    failures = []
    for source, path, rows_key, entity_key in SOURCES:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            results.append(
                history.ingest_document(
                    source=source,
                    document=document,
                    rows_key=rows_key,
                    entity_key=entity_key,
                    ingested_at=ingested_at,
                )
            )
        except (OSError, json.JSONDecodeError, ValueError) as error:
            failures.append({"source": source, "error": f"{type(error).__name__}: {error}"})
    health = {
        "status": "ok" if not failures and len(results) == len(SOURCES) else "degraded",
        "ingested_at": ingested_at,
        "database_backend": history.backend,
        "sources": results,
        "failures": failures,
        "historical_row_counts": history.counts(),
    }
    write_json(args.health_output, health)
    print(json.dumps(health, separators=(",", ":"), sort_keys=True))
    return 0 if not failures else 2


if __name__ == "__main__":
    raise SystemExit(main())
