#!/usr/bin/env python3
from __future__ import annotations

import argparse
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.strategy_policy import (
    compile_strategy_policy,
    write_strategy_policy,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compile constrained natural-language strategy policy to JSON."
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--text", help="Semicolon-separated policy directives.")
    source.add_argument("--input", type=Path, help="Text file containing directives.")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("user_data/signals/strategy_policy.json"),
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    text = args.text if args.text is not None else args.input.read_text(encoding="utf-8")
    policy = compile_strategy_policy(text)
    write_strategy_policy(args.output, policy)
    print(f"policy_id: {policy.policy_id}")
    print(f"policy_version: {policy.policy_version}")
    print(f"output: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
