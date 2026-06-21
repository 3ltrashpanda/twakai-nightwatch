#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.auto_router_policy import AutoRouterPolicyAgent


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create memory-backed router policy proposals from paper outcomes."
    )
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--min-closed-samples", type=int, default=3)
    parser.add_argument("--promote-win-rate", type=float, default=0.60)
    parser.add_argument("--demote-win-rate", type=float, default=0.35)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    payload = AutoRouterPolicyAgent(args.root).run(
        apply=args.apply,
        min_closed_samples=args.min_closed_samples,
        promote_win_rate=args.promote_win_rate,
        demote_win_rate=args.demote_win_rate,
    )
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
