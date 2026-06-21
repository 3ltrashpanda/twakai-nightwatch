#!/usr/bin/env python3
from __future__ import annotations

import argparse
import subprocess
import sys
import time


def main() -> int:
    parser = argparse.ArgumentParser(description="Continuously archive signal snapshots.")
    parser.add_argument("--interval", type=int, default=300)
    args = parser.parse_args()
    while True:
        started = time.monotonic()
        subprocess.run(
            [sys.executable, "-u", "scripts/ingest_signal_snapshots.py"],
            check=False,
        )
        time.sleep(max(1.0, args.interval - (time.monotonic() - started)))


if __name__ == "__main__":
    raise SystemExit(main())
