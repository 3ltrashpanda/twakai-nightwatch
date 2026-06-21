#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from control_plane.lab_service import TradingLab


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run TradingLab background workers without the dashboard server."
    )
    parser.add_argument("--root", default=str(REPO_ROOT))
    parser.add_argument("--health-file", default="user_data/signals/token_worker_health.json")
    parser.add_argument("--interval", type=int, default=30)
    return parser.parse_args()


def _health_payload(lab: TradingLab) -> dict:
    pool = lab.__class__._token_worker_pool
    workers = list(getattr(pool, "_workers", []) or [])
    registry = dict(getattr(pool, "_registry", {}) or {})
    alive = [worker.pair for worker in workers if worker.is_alive()]
    dead = [worker.pair for worker in workers if not worker.is_alive()]
    scores = []
    if pool is not None:
        try:
            scores = [score.__dict__ for score in pool.all_scores()]
        except Exception:
            scores = []
    return {
        "status": "ok" if workers and not dead else "degraded",
        "checked_at": int(time.time()),
        "registry_count": len(registry),
        "worker_count": len(workers),
        "alive_count": len(alive),
        "dead_count": len(dead),
        "alive_pairs": alive,
        "dead_pairs": dead,
        "sample_scores": scores[:25],
    }


def main() -> int:
    args = parse_args()
    root = Path(args.root).resolve()
    health_path = root / args.health_file
    health_path.parent.mkdir(parents=True, exist_ok=True)
    lab = TradingLab(root)
    print("TradingLab workers started", flush=True)
    while True:
        payload = _health_payload(lab)
        health_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        time.sleep(max(5, int(args.interval)))


if __name__ == "__main__":
    raise SystemExit(main())
