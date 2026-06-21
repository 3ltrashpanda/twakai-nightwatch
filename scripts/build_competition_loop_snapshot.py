#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.competition_loop import build_competition_loop


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build a TwakAI competition loop snapshot.")
    parser.add_argument("--root", default=str(REPO_ROOT))
    parser.add_argument("--output", default="user_data/agent/competition_loop.json")
    parser.add_argument("--print", action="store_true", dest="print_output")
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
    root = Path(args.root).resolve()
    payload = build_competition_loop(root)
    output = root / args.output
    write_json(output, payload)
    if args.print_output:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"competition_loop={output}")
        print(f"status={payload['overall_status']} decision_id={payload['decision_id']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
