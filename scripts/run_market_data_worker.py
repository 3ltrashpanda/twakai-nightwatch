#!/usr/bin/env python3
"""
Live market data worker.

Connects to Binance US WebSocket streams for each (pair, timeframe) in the
market watch config and processes completed candles through the fingerprint
engine in real time.

On startup:
  1. Reads the enabled pair/timeframe list from market_structure.sqlite
  2. Fetches up to 500 recent REST candles per pair to fill any gap since
     the last stored candle
  3. Opens a combined WebSocket stream for all pairs+timeframes
  4. On each closed candle: stores it, detects touches, records reactions

Usage:
  bin/python scripts/run_market_data_worker.py [--ws-host wss://stream.binance.us:9443]

Sharded usage (tiered ingestion, see docs/architecture-tiered-sharded.md):
  python scripts/run_market_data_worker.py --shard-index 0 --shard-count 4
  python scripts/run_market_data_worker.py --pairs BTC/USDT,ETH/USDT

When --shard-index/--shard-count (and --pairs) are omitted, the worker
processes the full enabled watch list exactly as before (no behavior change).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import sys
import time
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np
import pandas as pd
import websockets

import uuid

from event_pipeline.market_structure.fingerprint import (
    classify_outcome,
    get_fingerprint,
    record_reaction,
)
from event_pipeline.market_structure.level_detector import (
    MIN_CANDLES,
    compute_indicators,
    detect_touches_at,
)
from event_pipeline.market_structure.schema import ensure_schema, open_db, transaction
from event_pipeline.market_structure.signal_bridge import touch_to_signal


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s market-data %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("market-data")

DB_PATH = REPO_ROOT / "user_data" / "agent" / "market_structure.sqlite"
BINANCE_REST = "https://api.binance.us/api/v3/klines"
WS_HOST = "wss://stream.binance.us:9443"
REACTION_WINDOW = 3
REST_FILL_LIMIT = 500   # candles to backfill on startup

TF_MAP = {
    "1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m",
    "30m": "30m", "1h": "1h", "4h": "4h", "1d": "1d", "1w": "1w",
}


# Per-(pair,tf) rolling DataFrame cache for indicator computation.
# We keep the last 250 candles in memory — enough for SMA-200.
CANDLE_CACHE: dict[tuple[str, str], pd.DataFrame] = {}
CACHE_SIZE = 260


def pair_to_symbol(pair: str) -> str:
    return pair.replace("/", "").upper()


def symbol_to_pair(symbol: str) -> str:
    if symbol.endswith("USDT"):
        base = symbol[:-4]
        return f"{base}/USDT"
    return symbol


# Share the weight-aware Binance.US rate limiter so startup seeding cannot trip the
# IP-wide REQUEST_WEIGHT budget (429 → 418 ban would kill the whole feed).
from control_plane.token_worker import _BinanceRateLimiter  # noqa: E402
_RATE = _BinanceRateLimiter()


def rest_klines(pair: str, timeframe: str, limit: int = 500) -> list[dict]:
    import urllib.error
    symbol = pair_to_symbol(pair)
    tf = TF_MAP.get(timeframe, timeframe)
    url = f"{BINANCE_REST}?symbol={symbol}&interval={tf}&limit={limit}"
    weight = 1 if limit <= 100 else 2 if limit <= 500 else 5 if limit <= 1000 else 10
    try:
        _RATE.acquire(weight)
        with urllib.request.urlopen(url, timeout=15) as resp:  # noqa: S310
            _RATE.observe(resp.headers.get("X-MBX-USED-WEIGHT-1M"))
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        if exc.code in (418, 429):
            _RATE.observe(exc.headers.get("X-MBX-USED-WEIGHT-1M"), status=exc.code,
                          retry_after=exc.headers.get("Retry-After"))
        log.warning("REST fetch failed for %s %s: HTTP %s", pair, timeframe, exc.code)
        return []
    except Exception as exc:
        log.warning("REST fetch failed for %s %s: %s", pair, timeframe, exc)
        return []
    # Each row: [open_time_ms, open, high, low, close, volume, ...]
    rows = []
    for row in data:
        rows.append({
            "ts": int(row[0]) // 1000,  # ms → seconds
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
            "volume": float(row[5]),
        })
    return rows


def store_candles(conn, pair: str, timeframe: str, rows: list[dict], source: str = "rest") -> None:
    with transaction(conn):
        conn.executemany(
            "INSERT OR IGNORE INTO candles (pair,timeframe,ts,open,high,low,close,volume,source) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            [
                (pair, timeframe, r["ts"], r["open"], r["high"], r["low"],
                 r["close"], r["volume"], source)
                for r in rows
            ],
        )


def load_cache(conn, pair: str, timeframe: str) -> pd.DataFrame:
    rows = conn.execute(
        "SELECT ts,open,high,low,close,volume FROM candles "
        "WHERE pair=? AND timeframe=? ORDER BY ts DESC LIMIT ?",
        (pair, timeframe, CACHE_SIZE),
    ).fetchall()
    if not rows:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    df = df.set_index("ts").sort_index()
    return df


def process_closed_candle(
    conn, pair: str, timeframe: str, candle_row: dict
) -> None:
    """Run detection + reaction recording for one newly closed candle."""
    key = (pair, timeframe)
    df = CANDLE_CACHE.get(key)
    if df is None:
        df = load_cache(conn, pair, timeframe)
        CANDLE_CACHE[key] = df

    # Append new row
    new_row = pd.DataFrame(
        [{k: v for k, v in candle_row.items() if k != "ts"}],
        index=[candle_row["ts"]],
    )
    new_row.index.name = "ts"
    df = pd.concat([df, new_row])
    # Keep cache trimmed
    if len(df) > CACHE_SIZE:
        df = df.iloc[-CACHE_SIZE:]
    CANDLE_CACHE[key] = df

    if len(df) < MIN_CANDLES + REACTION_WINDOW:
        return

    indic = compute_indicators(df)
    touches = detect_touches_at(df, indic, pair, timeframe, idx=-1)

    if touches:
        with transaction(conn):
            conn.executemany(
                """
                INSERT OR IGNORE INTO level_touches
                  (touch_id, pair, timeframe, level_type, level_value, touch_ts,
                   close_at_touch, candle_pattern, volume_ratio, regime, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                [
                    (t.touch_id, t.pair, t.timeframe, t.level_type, t.level_value,
                     t.touch_ts, t.close_at_touch, t.candle_pattern,
                     t.volume_ratio, t.regime, t.created_at)
                    for t in touches
                ],
            )
        # Generate signals for touches that have a fingerprint edge
        signal_rows = []
        for touch in touches:
            fp = get_fingerprint(conn, pair, timeframe, touch.level_type)
            if fp is None:
                continue
            sig = touch_to_signal(touch, fp)
            if sig is None:
                continue
            import json as _json
            signal_rows.append((
                uuid.uuid4().hex[:20],
                sig.pair, sig.timeframe, touch.level_type,
                sig.direction, sig.confidence, sig.entry_type,
                _json.dumps(sig.reason_codes, separators=(",", ":")),
                sig.generated_at,
                # Record envelope: indicator fingerprint with a statistical edge.
                "fingerprint", touch.level_type, "statistical_edge",
            ))
            log.info("signal %s %s %s dir=%s conf=%.3f",
                     pair, timeframe, touch.level_type, sig.direction, sig.confidence)
        if signal_rows:
            with transaction(conn):
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO pending_signals
                      (signal_id, pair, timeframe, level_type, direction,
                       confidence, entry_type, reason_codes, generated_at,
                       source, event_type, confidence_kind)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    signal_rows,
                )
        for touch in touches:
            log.info("touch  %s %s %s @ %.4f  pattern=%s  vol=%.2fx",
                     pair, timeframe, touch.level_type, touch.level_value,
                     touch.candle_pattern, touch.volume_ratio)

    # Measure reactions for touches that are now REACTION_WINDOW candles old
    pending = conn.execute(
        """
        SELECT t.touch_id, t.close_at_touch, t.level_value, t.touch_ts
        FROM level_touches t
        LEFT JOIN level_reactions r ON r.touch_id = t.touch_id
        WHERE t.pair=? AND t.timeframe=? AND r.touch_id IS NULL
        """,
        (pair, timeframe),
    ).fetchall()

    atr_arr = indic["atr14"]
    close_arr = df["close"].to_numpy(dtype=float)
    high_arr = df["high"].to_numpy(dtype=float)
    low_arr = df["low"].to_numpy(dtype=float)
    ts_arr = np.array(df.index, dtype="int64")

    for row in pending:
        touch_ts = int(row["touch_ts"])
        touch_idx = int(np.searchsorted(ts_arr, touch_ts))
        measure_idx = touch_idx + REACTION_WINDOW
        if measure_idx >= len(df):
            continue  # window not yet closed
        atr_val = float(atr_arr[touch_idx]) if not np.isnan(atr_arr[touch_idx]) else 1e-6
        reaction = classify_outcome(
            float(row["close_at_touch"]),
            high_arr[touch_idx + 1:measure_idx + 1],
            low_arr[touch_idx + 1:measure_idx + 1],
            close_arr[touch_idx + 1:measure_idx + 1],
            atr_val,
            float(row["level_value"]),
        )
        if reaction is None:
            continue
        reaction.touch_id = row["touch_id"]
        record_reaction(conn, reaction)
        log.debug("reaction %s → %s  intensity=%.2f", row["touch_id"][:8], reaction.outcome, reaction.atr_intensity)


async def stream_worker(conn, pairs_tfs: list[tuple[str, str]], ws_host: str) -> None:
    """Open a combined WebSocket stream and process closed candles."""
    stream_names = "/".join(
        f"{pair_to_symbol(pair).lower()}@kline_{tf}"
        for pair, tf in pairs_tfs
    )
    uri = f"{ws_host}/stream?streams={stream_names}"
    log.info("Connecting to %s streams", len(pairs_tfs))

    reconnect_delay = 5
    while True:
        try:
            async with websockets.connect(uri, ping_interval=20, ping_timeout=30) as ws:
                log.info("WebSocket connected")
                reconnect_delay = 5
                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                        data = msg.get("data", {})
                        if data.get("e") != "kline":
                            continue
                        k = data["k"]
                        if not k["x"]:  # candle not closed yet
                            continue
                        symbol = k["s"]
                        tf = k["i"]
                        pair = symbol_to_pair(symbol)
                        candle = {
                            "ts": int(k["t"]) // 1000,
                            "open": float(k["o"]),
                            "high": float(k["h"]),
                            "low": float(k["l"]),
                            "close": float(k["c"]),
                            "volume": float(k["v"]),
                        }
                        store_candles(conn, pair, tf, [candle], source="ws")
                        process_closed_candle(conn, pair, tf, candle)
                    except Exception as exc:
                        log.exception("Error processing message: %s", exc)
        except (websockets.exceptions.ConnectionClosed, OSError) as exc:
            log.warning("WebSocket disconnected (%s). Reconnecting in %ds…", exc, reconnect_delay)
            await asyncio.sleep(reconnect_delay)
            reconnect_delay = min(reconnect_delay * 2, 120)


def shard_assignment(pairs: list[str], shard_count: int) -> dict[str, int]:
    """Balanced round-robin assignment of distinct *pairs* to shards.

    Sorting first makes it deterministic and stable across processes/hosts, and
    round-robin over the sorted list gives near-equal pair counts per shard
    (unlike md5-mod which clumps unevenly across a small pair universe). All
    timeframes for a pair share the pair's shard.
    """
    distinct = sorted(set(pairs))
    return {p: i % shard_count for i, p in enumerate(distinct)}


def pair_in_shard(pair: str, shard_index: int, shard_count: int, universe: list[str]) -> bool:
    """Whether `pair` belongs to `shard_index` under balanced round-robin over
    the given pair `universe`."""
    return shard_assignment(universe, shard_count).get(pair) == shard_index


def filter_watch_list(
    watch: list[tuple[str, str]],
    shard_index: int | None = None,
    shard_count: int | None = None,
    pairs: list[str] | None = None,
) -> list[tuple[str, str]]:
    """Filter a (pair, timeframe) list for an ingestion shard.

    No-op (returns ``watch`` unchanged, order preserved) when neither an
    explicit ``pairs`` allow-list nor a complete ``--shard-index/--shard-count``
    pair are supplied. All timeframes for a selected pair stay together. Shards
    are balanced round-robin over the distinct pairs actually present in ``watch``
    (no-address coins are already excluded upstream by being disabled in
    market_watch_config, so they never reach a shard).
    """
    result = watch
    if pairs:
        allow = {p.strip().upper() for p in pairs if p.strip()}
        result = [(p, tf) for (p, tf) in result if p.upper() in allow]
    if shard_index is not None and shard_count is not None:
        assignment = shard_assignment([p for (p, _) in result], shard_count)
        result = [(p, tf) for (p, tf) in result if assignment.get(p) == shard_index]
    return result


def get_watch_list(
    conn,
    shard_index: int | None = None,
    shard_count: int | None = None,
    pairs: list[str] | None = None,
) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT pair, timeframe FROM market_watch_config WHERE enabled=1"
    ).fetchall()
    watch = [(r["pair"], r["timeframe"]) for r in rows]
    return filter_watch_list(watch, shard_index, shard_count, pairs)


def fill_recent_candles(conn, pairs_tfs: list[tuple[str, str]]) -> None:
    for pair, tf in pairs_tfs:
        last = conn.execute(
            "SELECT MAX(ts) as ts FROM candles WHERE pair=? AND timeframe=?",
            (pair, tf),
        ).fetchone()
        last_ts = last["ts"] if last and last["ts"] else 0
        rows = rest_klines(pair, tf, limit=REST_FILL_LIMIT)
        new_rows = [r for r in rows if r["ts"] > last_ts]
        if new_rows:
            store_candles(conn, pair, tf, new_rows, source="rest")
            log.info("REST fill %s %s: +%d candles", pair, tf, len(new_rows))


async def main_async(
    ws_host: str,
    shard_index: int | None = None,
    shard_count: int | None = None,
    pairs: list[str] | None = None,
) -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = open_db(DB_PATH)
    ensure_schema(conn)

    watch = get_watch_list(conn, shard_index, shard_count, pairs)
    if shard_index is not None and shard_count is not None:
        shard_pairs = sorted({p for p, _ in watch})
        log.info(
            "Shard %d/%d: %d pair(s), %d (pair,tf) streams: %s",
            shard_index, shard_count, len(shard_pairs), len(watch),
            ", ".join(shard_pairs),
        )
    if not watch:
        log.warning(
            "No pairs in market_watch_config matched the watch filter. "
            "Add rows to market_structure.sqlite or use the dashboard to configure."
        )
        return

    log.info("Filling recent candles via REST…")
    fill_recent_candles(conn, watch)

    # Pre-load caches
    for pair, tf in watch:
        CANDLE_CACHE[(pair, tf)] = load_cache(conn, pair, tf)
        log.info("Cache loaded %s %s: %d candles", pair, tf, len(CANDLE_CACHE[(pair, tf)]))

    await stream_worker(conn, watch, ws_host)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="TwakAI live market data worker")
    parser.add_argument("--ws-host", default=WS_HOST)
    parser.add_argument(
        "--shard-index", type=int, default=None,
        help="This shard's index (0-based). Requires --shard-count. "
             "Omit both for the full watch list (default).",
    )
    parser.add_argument(
        "--shard-count", type=int, default=None,
        help="Total number of ingestion shards. Requires --shard-index.",
    )
    parser.add_argument(
        "--pairs", default=None,
        help="Optional comma-separated explicit pair allow-list "
             "(e.g. BTC/USDT,ETH/USDT). Combined with shard filter if both given.",
    )
    args = parser.parse_args()
    if (args.shard_index is None) != (args.shard_count is None):
        parser.error("--shard-index and --shard-count must be supplied together")
    if args.shard_count is not None:
        if args.shard_count < 1:
            parser.error("--shard-count must be >= 1")
        if not (0 <= args.shard_index < args.shard_count):
            parser.error("--shard-index must be in [0, --shard-count)")
    return args


def main() -> int:
    args = parse_args()
    pairs = (
        [p for p in args.pairs.split(",") if p.strip()]
        if args.pairs else None
    )
    asyncio.run(
        main_async(args.ws_host, args.shard_index, args.shard_count, pairs)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
