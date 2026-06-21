#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.cmc_skills import evaluate_cmc_skills


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate adapted CMC trading skills.")
    parser.add_argument(
        "--snapshot-dir",
        type=Path,
        default=Path("user_data/signals/cmc_skills"),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("user_data/signals/cmc_skill_signals.json"),
    )
    args = parser.parse_args()
    result = evaluate_cmc_skills(args.snapshot_dir)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n",
        encoding="ascii",
    )
    temporary.replace(args.output)
    print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
