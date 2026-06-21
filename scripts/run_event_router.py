#!/usr/bin/env python3
from __future__ import annotations

import argparse
import subprocess
import sys
import time


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Refresh event routes on a fixed interval.")
    parser.add_argument("--interval", type=int, default=900)
    parser.add_argument("--initial-delay", type=int, default=90)
    parser.add_argument("--run-once", action="store_true")
    parser.add_argument("--refresh-data", action="store_true")
    parser.add_argument("--config", default="user_data/config.json")
    parser.add_argument(
        "--router-script",
        default="scripts/route_live_fingerprints.py",
    )
    parser.add_argument("router_args", nargs=argparse.REMAINDER)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    router_args = list(args.router_args)
    if router_args[:1] == ["--"]:
        router_args = router_args[1:]
    if not args.run_once and args.initial_delay > 0:
        time.sleep(args.initial_delay)
    while True:
        started = time.monotonic()
        if args.refresh_data:
            pairs = [
                router_args[index + 1]
                for index, value in enumerate(router_args[:-1])
                if value == "--pair"
            ]
            refresh = subprocess.run(
                [
                    "freqtrade",
                    "download-data",
                    "--config",
                    args.config,
                    "--timeframes",
                    "5m",
                    "--pairs",
                    *pairs,
                ],
                check=False,
            )
            if refresh.returncode != 0:
                print(
                    "market_data_refresh_failed=1; rebuilding with local candles",
                    flush=True,
                )
        result = subprocess.run(
            [sys.executable, "-u", args.router_script, *router_args],
            check=False,
        )
        if args.run_once:
            return result.returncode
        elapsed = time.monotonic() - started
        time.sleep(max(1.0, args.interval - elapsed))


if __name__ == "__main__":
    raise SystemExit(main())
