#!/usr/bin/env python3
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.cmc_skills import altcoin_breakout_scanner_spot


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="ascii",
    )
    temporary.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one CMC scanner shard.")
    parser.add_argument("--shard-index", type=int, required=True)
    parser.add_argument("--shard-count", type=int, default=4)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument(
        "--competition-config",
        type=Path,
        default=Path("user_data/signals/competition.json"),
    )
    parser.add_argument(
        "--technical-input",
        type=Path,
        default=Path("user_data/signals/cmc_skills/altcoin_technical.json"),
    )
    parser.add_argument(
        "--market-input",
        type=Path,
        default=Path("user_data/signals/cmc_skills/marketcap_technical.json"),
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("user_data/signals/cmc_skills/shards"),
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("user_data/data/binanceus"),
    )
    args = parser.parse_args()
    if not 0 <= args.shard_index < args.shard_count:
        raise ValueError("shard index must be within shard count")

    competition = json.loads(args.competition_config.read_text(encoding="utf-8"))
    symbols = sorted(set(competition.get("eligible_symbols", [])))
    assigned = [
        symbol for position, symbol in enumerate(symbols)
        if position % args.shard_count == args.shard_index
    ]
    technical = json.loads(args.technical_input.read_text(encoding="utf-8"))
    market = json.loads(args.market_input.read_text(encoding="utf-8"))

    def local_technical(symbol: str) -> dict | None:
        paths = [
            args.data_dir / f"{symbol}_USDT-1h.feather",
            args.data_dir / f"{symbol}_USDT-15m.feather",
            args.data_dir / f"{symbol}_USDT-5m.feather",
        ]
        path = next((candidate for candidate in paths if candidate.exists()), None)
        if path is None:
            return None
        try:
            frame = pd.read_feather(path, columns=["high", "low", "close"])
        except ImportError:
            return None
        if len(frame) < 35:
            return None
        close = frame["close"].astype(float)
        delta = close.diff()
        gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
        relative_strength = gain / loss.replace(0, float("nan"))
        rsi14 = 100 - (100 / (1 + relative_strength))
        ema7 = close.ewm(span=7, adjust=False).mean()
        ema30 = close.ewm(span=30, adjust=False).mean()
        macd = close.ewm(span=12, adjust=False).mean() - close.ewm(
            span=26, adjust=False
        ).mean()
        signal = macd.ewm(span=9, adjust=False).mean()
        window = frame.tail(24)
        pivot = (
            float(window["high"].max())
            + float(window["low"].min())
            + float(close.iloc[-1])
        ) / 3
        return {
            "moving_averages": {
                "exponential_moving_average_7_day": float(ema7.iloc[-1]),
                "exponential_moving_average_30_day": float(ema30.iloc[-1]),
            },
            "macd": {"histogram": float((macd - signal).iloc[-1])},
            "rsi": {"rsi14": float(rsi14.iloc[-1])},
            "pivotPoint": pivot,
        }

    def scan(symbol: str) -> dict:
        payload = technical.get(symbol)
        data_source = "coinmarketcap_mcp"
        if payload is None:
            payload = local_technical(symbol)
            data_source = "freqtrade_candle_fallback"
        if payload is None:
            return {
                "pair": f"{symbol}/USDT",
                "state": "technical_data_unavailable",
                "score": 0.0,
                "data_available": False,
                "data_source": "unavailable",
            }
        candidate = altcoin_breakout_scanner_spot({symbol: payload}, market)[
            "candidates"
        ][0]
        candidate["data_available"] = True
        candidate["data_source"] = data_source
        return candidate

    with ThreadPoolExecutor(max_workers=max(1, min(args.threads, 32))) as executor:
        candidates = list(executor.map(scan, assigned))
    candidates.sort(key=lambda row: (-row["score"], row["pair"]))
    generated_at = int(datetime.now(timezone.utc).timestamp())
    payload = {
        "shard_index": args.shard_index,
        "shard_count": args.shard_count,
        "threads": args.threads,
        "generated_at": generated_at,
        "assigned_count": len(assigned),
        "scanned_count": sum(row["data_available"] for row in candidates),
        "missing_count": sum(not row["data_available"] for row in candidates),
        "candidates": candidates,
    }
    write_json(args.output_dir / f"shard-{args.shard_index}.json", payload)
    print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
