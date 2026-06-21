#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import signal
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from microstructure.binance_us import BinanceUsMicrostructureClient
from microstructure.features import build_window


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Paper-only sub-minute microstructure collector.")
    parser.add_argument("--pair", default="BTC/USDT")
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--window-seconds", type=int, default=30)
    parser.add_argument("--samples", type=int)
    parser.add_argument("--output-dir", type=Path, default=Path("reports/microstructure"))
    return parser.parse_args()


def append_jsonl(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="ascii") as handle:
        handle.write(json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n")


def main() -> int:
    args = parse_args()
    client = BinanceUsMicrostructureClient()
    raw_path = args.output_dir / f"{args.pair.replace('/', '_')}_raw.jsonl"
    windows_path = args.output_dir / f"{args.pair.replace('/', '_')}_{args.window_seconds}s.jsonl"
    books = []
    trades = []
    last_trade_id = None
    stopping = False

    def stop(*_args):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    sample_count = 0
    window_started = time.monotonic()
    while not stopping and (args.samples is None or sample_count < args.samples):
        cycle_started = time.monotonic()
        book = client.fetch_book(args.pair)
        new_trades = client.fetch_trades(args.pair, after_trade_id=last_trade_id)
        if last_trade_id is None and new_trades:
            last_trade_id = new_trades[-1].trade_id
            new_trades = []
        elif new_trades:
            last_trade_id = new_trades[-1].trade_id
        books.append(book)
        trades.extend(new_trades)
        append_jsonl(
            raw_path,
            {
                "book": book.to_dict(),
                "trades": [trade.to_dict() for trade in new_trades],
            },
        )
        sample_count += 1
        if time.monotonic() - window_started >= args.window_seconds and books:
            window = build_window(books, trades)
            append_jsonl(windows_path, window.to_dict())
            print(json.dumps(window.to_dict(), sort_keys=True), flush=True)
            books = []
            trades = []
            window_started = time.monotonic()
        time.sleep(max(0.0, args.interval - (time.monotonic() - cycle_started)))
    if books:
        window = build_window(books, trades)
        append_jsonl(windows_path, window.to_dict())
        print(json.dumps(window.to_dict(), sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
