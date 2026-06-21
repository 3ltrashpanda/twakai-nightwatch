#!/usr/bin/env python3
"""
Bootstrap the market structure fingerprint database from existing Feather files.

Usage:
  bin/python scripts/bootstrap_fingerprints.py [--pairs BNB/USDT,ETH/USDT] [--timeframes 5m,15m,1h]

Reads every approved (pair, timeframe) Feather file, runs the level detector
over the full history, measures reaction outcomes for each touch, and writes the
aggregated fingerprints to user_data/agent/market_structure.sqlite.

Safe to re-run: existing touches and reactions are skipped (INSERT OR IGNORE).
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np
import pandas as pd

from event_pipeline.market_structure.candlestick import detect_pattern
from event_pipeline.market_structure.fingerprint import (
    classify_outcome,
    record_reaction,
    _update_fingerprint,
)
from event_pipeline.market_structure.level_detector import (
    MIN_CANDLES,
    compute_indicators,
    detect_touches_at,
)
from event_pipeline.market_structure.schema import ensure_schema, open_db, transaction


DATA_DIR = REPO_ROOT / "user_data" / "data" / "binanceus"
DB_PATH = REPO_ROOT / "user_data" / "agent" / "market_structure.sqlite"

DEFAULT_TIMEFRAMES = ["5m", "15m", "1h"]
REACTION_WINDOW = 3


def feather_path(pair: str, timeframe: str) -> Path:
    symbol = pair.replace("/", "_")
    return DATA_DIR / f"{symbol}-{timeframe}.feather"


def load_feather(path: Path) -> pd.DataFrame | None:
    try:
        df = pd.read_feather(path)
    except Exception as exc:
        print(f"  SKIP  {path.name}: {exc}")
        return None
    # Freqtrade feather uses 'date' column as datetime64[ms, UTC]
    if "date" in df.columns:
        df["ts"] = (df["date"].astype("int64") // 1_000).astype("int64")  # ms → seconds
        df = df.rename(columns={"open": "open", "high": "high", "low": "low",
                                 "close": "close", "volume": "volume"})
    elif "ts" not in df.columns:
        print(f"  SKIP  {path.name}: no 'date' or 'ts' column")
        return None
    df = df.set_index("ts").sort_index()
    for col in ("open", "high", "low", "close", "volume"):
        if col not in df.columns:
            print(f"  SKIP  {path.name}: missing column '{col}'")
            return None
    return df[["open", "high", "low", "close", "volume"]]


def load_db_candles(conn, pair: str, timeframe: str) -> pd.DataFrame | None:
    rows = conn.execute(
        """
        SELECT ts, open, high, low, close, volume
        FROM candles
        WHERE pair=? AND timeframe=?
        ORDER BY ts
        """,
        (pair, timeframe),
    ).fetchall()
    if not rows:
        return None
    df = pd.DataFrame(
        [
            {
                "ts": int(row["ts"]),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row["volume"]),
            }
            for row in rows
        ]
    )
    return df.set_index("ts")[["open", "high", "low", "close", "volume"]]


def bootstrap_pair_timeframe(
    conn,
    pair: str,
    timeframe: str,
    verbose: bool = True,
    fallback_db: bool = False,
) -> tuple[int, int]:
    """Process one (pair, timeframe). Returns (touches_added, reactions_added).

    Strategy: collect everything in memory then do two bulk INSERTs to avoid
    per-candle SQLite round-trips that dominated the original approach.
    """
    path = feather_path(pair, timeframe)
    if not path.exists():
        df = load_db_candles(conn, pair, timeframe) if fallback_db else None
        if df is None:
            if verbose:
                print(f"  MISS  {pair} {timeframe}")
            return 0, 0
    else:
        df = load_feather(path)
    if df is None or len(df) < MIN_CANDLES + REACTION_WINDOW:
        if verbose:
            print(f"  SKIP  {pair} {timeframe}: insufficient rows ({len(df) if df is not None else 0})")
        return 0, 0

    if verbose:
        print(f"  PROC  {pair} {timeframe}: {len(df)} candles ...", end="", flush=True)

    # Bulk-store all candles
    candle_rows = [
        (pair, timeframe, int(ts), float(row.open), float(row.high),
         float(row.low), float(row.close), float(row.volume), "feather")
        for ts, row in df.iterrows()
    ]
    with transaction(conn):
        conn.executemany(
            "INSERT OR IGNORE INTO candles (pair,timeframe,ts,open,high,low,close,volume,source) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            candle_rows,
        )

    # Compute indicators once for the entire dataset
    indic = compute_indicators(df)
    high_arr = df["high"].to_numpy(dtype=float)
    low_arr  = df["low"].to_numpy(dtype=float)
    close_arr = df["close"].to_numpy(dtype=float)
    atr_arr  = indic["atr14"]
    n = len(df)

    # Collect touches + reactions in memory
    touch_rows: list[tuple] = []
    reaction_rows: list[tuple] = []
    seen_keys: set[tuple] = set()  # (ts, level_type) dedup within this run

    for i in range(MIN_CANDLES, n - REACTION_WINDOW):
        touches = detect_touches_at(df, indic, pair, timeframe, idx=i)
        for touch in touches:
            key = (touch.touch_ts, touch.level_type)
            if key in seen_keys:
                continue
            seen_keys.add(key)

            touch_rows.append((
                touch.touch_id, pair, timeframe, touch.level_type,
                touch.level_value, touch.touch_ts, touch.close_at_touch,
                touch.candle_pattern, touch.volume_ratio,
                touch.regime, touch.created_at,
            ))

            # Immediate reaction measurement (all candles are available)
            w_end = i + REACTION_WINDOW + 1
            if w_end > n:
                continue
            atr_val = float(atr_arr[i]) if not np.isnan(atr_arr[i]) else 1e-6
            reaction = classify_outcome(
                touch.close_at_touch,
                high_arr[i + 1:w_end],
                low_arr[i + 1:w_end],
                close_arr[i + 1:w_end],
                atr_val,
                touch.level_value,
            )
            if reaction is None:
                continue
            reaction.touch_id = touch.touch_id
            reaction_rows.append((
                reaction.touch_id, reaction.outcome,
                reaction.max_up_pct, reaction.max_down_pct,
                reaction.close_3_delta_pct, reaction.atr_intensity,
                reaction.follow_through_candles, reaction.measured_at,
            ))

    # Bulk-insert touches
    if touch_rows:
        with transaction(conn):
            conn.executemany(
                """
                INSERT OR IGNORE INTO level_touches
                  (touch_id, pair, timeframe, level_type, level_value, touch_ts,
                   close_at_touch, candle_pattern, volume_ratio, regime, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                touch_rows,
            )

    # Bulk-insert reactions
    if reaction_rows:
        with transaction(conn):
            conn.executemany(
                """
                INSERT OR IGNORE INTO level_reactions
                  (touch_id, outcome, max_up_pct, max_down_pct,
                   close_3_delta_pct, atr_intensity, follow_through_candles, measured_at)
                VALUES (?,?,?,?,?,?,?,?)
                """,
                reaction_rows,
            )

    # Rebuild fingerprint aggregates for this pair+timeframe
    level_types = {t[3] for t in touch_rows}  # index 3 = level_type column
    for lt in level_types:
        _update_fingerprint(conn, pair, timeframe, lt)

    if verbose:
        print(f" → {len(touch_rows)} touches, {len(reaction_rows)} reactions")

    return len(touch_rows), len(reaction_rows)


def parse_args() -> argparse.Namespace:
    available_pairs = sorted(
        set(p.stem.rsplit("-", 1)[0].replace("_", "/") + "/USDT"
            for p in DATA_DIR.glob("*.feather") if "_USDT-" in p.stem)
        if DATA_DIR.exists() else []
    )
    # Deduplicate cleanly
    seen = set()
    pairs = []
    for p in sorted(DATA_DIR.glob("*_USDT-*.feather")):
        symbol = p.stem.split("-")[0].replace("_", "/")
        if symbol not in seen:
            seen.add(symbol)
            pairs.append(symbol)

    parser = argparse.ArgumentParser(description="Bootstrap fingerprint DB from Feather files.")
    parser.add_argument(
        "--pairs",
        default=",".join(pairs),
        help="Comma-separated pair list (default: all available)",
    )
    parser.add_argument(
        "--timeframes",
        default=",".join(DEFAULT_TIMEFRAMES),
        help="Comma-separated timeframe list",
    )
    parser.add_argument("--verbose", action="store_true", default=True)
    parser.add_argument(
        "--fallback-db",
        action="store_true",
        help="When a Feather file is absent, bootstrap from candles already in SQLite.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    pairs = [p.strip() for p in args.pairs.split(",") if p.strip()]
    timeframes = [t.strip() for t in args.timeframes.split(",") if t.strip()]

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = open_db(DB_PATH)
    ensure_schema(conn)

    total_touches = 0
    total_reactions = 0
    started = time.time()

    print(f"Bootstrap: {len(pairs)} pairs × {len(timeframes)} timeframes")
    for pair in pairs:
        for tf in timeframes:
            t, r = bootstrap_pair_timeframe(
                conn,
                pair,
                tf,
                verbose=args.verbose,
                fallback_db=args.fallback_db,
            )
            total_touches += t
            total_reactions += r

    elapsed = time.time() - started
    print(f"\nDone in {elapsed:.1f}s  —  {total_touches} touches, {total_reactions} reactions")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
