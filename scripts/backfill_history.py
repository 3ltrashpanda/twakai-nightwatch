#!/usr/bin/env python3
"""
Historical + ongoing candle backfill across all timeframes and all pairs.

Primary source: Binance US klines REST (paged, 1000/candle).
Secondary: any source reachable later (CMC last-price) is used by the live
gap-filler, not this historical pager — full OHLCV history needs an exchange.

Writes into the live market_structure sqlite (source of truth for active
trading) AND, with --feathers, exports per-(pair,timeframe) feathers so the
offline fingerprint + cointopography rebuild tools see the full history too.

Design goals:
  * Idempotent  — INSERT OR IGNORE; re-running never duplicates.
  * Resumable   — by default continues from the newest stored candle per
                  (pair, timeframe); --full re-pages from the horizon.
  * Ongoing     — safe to run on a timer; each run extends history to now and
                  fills any gaps the live WS worker missed.

Usage:
  bin/python scripts/backfill_history.py [--pair BTC/USDT ...]
      [--timeframes 1m,5m,15m,1h,1d,1w] [--full] [--feathers] [--quiet]
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
import urllib.parse
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.market_structure.schema import open_db, ensure_schema, transaction

DB_PATH = REPO_ROOT / "user_data" / "agent" / "market_structure.sqlite"
DATA_DIR = REPO_ROOT / "user_data" / "data" / "binanceus"
BINANCE_REST = "https://api.binance.us/api/v3/klines"

# Binance interval code + candle length (seconds).
TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "1d": 86400, "1w": 604800}

# How far back to seed each timeframe (days). 1m is a rolling recent window
# (entry timing); structural timeframes get a full year+; daily/weekly go deep
# and cost almost nothing.
HORIZON_DAYS = {"1m": 30, "5m": 365, "15m": 365, "1h": 365, "1d": 1825, "1w": 1825}

DEFAULT_TIMEFRAMES = ["1m", "5m", "15m", "1h", "1d", "1w"]
PAGE = 1000
SLEEP_BETWEEN = 0.25   # be gentle on the REST weight budget


def _log(msg: str, quiet: bool = False) -> None:
    if not quiet:
        print(f"backfill: {msg}", flush=True)


def pair_to_symbol(pair: str) -> str:
    return pair.replace("/", "").upper()


def fetch_klines(pair: str, timeframe: str, start_ms: int, end_ms: int) -> list[dict]:
    """One REST page of klines [start_ms, end_ms)."""
    params = urllib.parse.urlencode({
        "symbol": pair_to_symbol(pair), "interval": timeframe,
        "startTime": start_ms, "endTime": end_ms, "limit": PAGE,
    })
    url = f"{BINANCE_REST}?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "twakai-backfill/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
        data = json.loads(resp.read())
    rows = []
    for r in data:
        rows.append({
            "ts": int(r[0]) // 1000,
            "open": float(r[1]), "high": float(r[2]), "low": float(r[3]),
            "close": float(r[4]), "volume": float(r[5]),
        })
    return rows


def store(conn, pair: str, timeframe: str, rows: list[dict]) -> int:
    if not rows:
        return 0
    with transaction(conn):
        conn.executemany(
            "INSERT OR IGNORE INTO candles (pair,timeframe,ts,open,high,low,close,volume,source) "
            "VALUES (?,?,?,?,?,?,?,?, 'rest_backfill')",
            [(pair, timeframe, r["ts"], r["open"], r["high"], r["low"],
              r["close"], r["volume"]) for r in rows],
        )
    return len(rows)


def newest_ts(conn, pair: str, timeframe: str) -> int | None:
    row = conn.execute(
        "SELECT MAX(ts) FROM candles WHERE pair=? AND timeframe=?", (pair, timeframe)
    ).fetchone()
    return int(row[0]) if row and row[0] else None


def backfill_one(conn, pair: str, timeframe: str, *, full: bool, quiet: bool) -> dict:
    tf_s = TF_SECONDS[timeframe]
    now_ms = int(time.time() * 1000)
    horizon_ms = now_ms - HORIZON_DAYS[timeframe] * 86400 * 1000

    if full:
        cursor_ms = horizon_ms
    else:
        last = newest_ts(conn, pair, timeframe)
        # Resume just after the newest stored candle (or from horizon if empty).
        cursor_ms = max(horizon_ms, (last + tf_s) * 1000) if last else horizon_ms

    total = 0
    pages = 0
    while cursor_ms < now_ms:
        try:
            rows = fetch_klines(pair, timeframe, cursor_ms, now_ms)
        except Exception as exc:
            _log(f"{pair} {timeframe} fetch error @ {cursor_ms}: {exc}", quiet)
            break
        if not rows:
            break
        total += store(conn, pair, timeframe, rows)
        pages += 1
        last_ts = rows[-1]["ts"]
        next_ms = (last_ts + tf_s) * 1000
        if next_ms <= cursor_ms:   # no forward progress → done
            break
        cursor_ms = next_ms
        if len(rows) < PAGE:       # last partial page → caught up
            break
        time.sleep(SLEEP_BETWEEN)
    return {"pair": pair, "timeframe": timeframe, "stored": total, "pages": pages}


def export_feather(conn, pair: str, timeframe: str) -> int:
    """Export the full sqlite history for (pair, tf) to a freqtrade-style feather
    so the offline fingerprint/cointopography rebuild tools see all data."""
    import pandas as pd
    rows = conn.execute(
        "SELECT ts, open, high, low, close, volume FROM candles "
        "WHERE pair=? AND timeframe=? ORDER BY ts ASC", (pair, timeframe)
    ).fetchall()
    if not rows:
        return 0
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    df["date"] = pd.to_datetime(df["ts"], unit="s", utc=True)
    df = df[["date", "open", "high", "low", "close", "volume"]]
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out = DATA_DIR / f"{pair.replace('/', '_')}-{timeframe}.feather"
    df.reset_index(drop=True).to_feather(out)
    return len(df)


def all_pairs(conn) -> list[str]:
    return sorted({r[0] for r in conn.execute("SELECT DISTINCT pair FROM market_watch_config")})


def main() -> int:
    ap = argparse.ArgumentParser(description="Backfill historical candles across timeframes.")
    ap.add_argument("--pair", action="append", dest="pairs", help="Repeat for multiple pairs.")
    ap.add_argument("--timeframes", default=",".join(DEFAULT_TIMEFRAMES))
    ap.add_argument("--full", action="store_true", help="Re-page from the horizon (ignore stored max).")
    ap.add_argument("--feathers", action="store_true", help="Also export feathers for the rebuild tools.")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    tfs = [t.strip() for t in args.timeframes.split(",") if t.strip() in TF_SECONDS]
    conn = open_db(DB_PATH)
    ensure_schema(conn)
    pairs = args.pairs or all_pairs(conn)

    t0 = time.time()
    grand = 0
    for pair in pairs:
        for tf in tfs:
            res = backfill_one(conn, pair, tf, full=args.full, quiet=args.quiet)
            grand += res["stored"]
            note = ""
            if args.feathers:
                n = export_feather(conn, pair, tf)
                note = f" → feather {n}"
            _log(f"{pair:11} {tf:3} +{res['stored']:>6} ({res['pages']}p){note}", args.quiet)
    conn.close()
    _log(f"done: {grand} candles across {len(pairs)} pairs × {len(tfs)} tfs "
         f"in {time.time()-t0:.0f}s", args.quiet)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
