#!/usr/bin/env python3
from __future__ import annotations

import argparse
import subprocess
import sys
import time


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run confirmation collection on a fixed interval.")
    parser.add_argument("--interval", type=int, default=900)
    parser.add_argument("--run-once", action="store_true")
    parser.add_argument("collector_args", nargs=argparse.REMAINDER)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    collector_args = list(args.collector_args)
    if collector_args[:1] == ["--"]:
        collector_args = collector_args[1:]
    while True:
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, "-u", "scripts/collect_confirmation_signals.py", *collector_args],
            check=False,
        )
        if args.run_once:
            return result.returncode
        elapsed = time.monotonic() - started
        time.sleep(max(1.0, args.interval - elapsed))


if __name__ == "__main__":
    raise SystemExit(main())
