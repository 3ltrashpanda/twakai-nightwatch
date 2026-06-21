#!/usr/bin/env python3
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import time


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="ascii",
    )
    temporary.replace(path)


def aggregate(shard_dir: Path, shard_count: int) -> dict:
    shards = [read_json(shard_dir / f"shard-{index}.json") for index in range(shard_count)]
    healthy = [shard for shard in shards if shard]
    candidates = [
        candidate
        for shard in healthy
        for candidate in shard.get("candidates", [])
    ]
    candidates.sort(key=lambda row: (-float(row.get("score", 0.0)), row["pair"]))
    return {
        "skill": "altcoin_breakout_scanner_spot",
        "generated_at": int(datetime.now(timezone.utc).timestamp()),
        "orchestration": {
            "mode": "docker_shards_with_thread_pools",
            "expected_shards": shard_count,
            "healthy_shards": len(healthy),
            "threads_per_shard": max(
                (int(shard.get("threads", 0)) for shard in healthy),
                default=0,
            ),
        },
        "eligible_count": sum(int(shard.get("assigned_count", 0)) for shard in healthy),
        "scanned_count": sum(int(shard.get("scanned_count", 0)) for shard in healthy),
        "missing_count": sum(int(shard.get("missing_count", 0)) for shard in healthy),
        "candidates": candidates,
        "direct_trade_trigger": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Aggregate CMC scanner shards.")
    parser.add_argument("--shard-count", type=int, default=4)
    parser.add_argument("--interval", type=int, default=300)
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--shard-dir",
        type=Path,
        default=Path("user_data/signals/cmc_skills/shards"),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("user_data/signals/cmc_skills/all_pairs_scanner.json"),
    )
    args = parser.parse_args()
    while True:
        payload = aggregate(args.shard_dir, args.shard_count)
        write_json(args.output, payload)
        print(json.dumps(payload, separators=(",", ":"), sort_keys=True), flush=True)
        if args.once:
            return 0
        time.sleep(max(args.interval, 5))


if __name__ == "__main__":
    raise SystemExit(main())
