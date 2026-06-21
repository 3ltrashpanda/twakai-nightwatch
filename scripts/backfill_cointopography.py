#!/usr/bin/env python3
"""Backfill cointopography zones + zone-event fingerprint history.

For each pair with 5m feather data this:
  1. detect_key_levels -> zones; persist to liquidity_zones (the live map)
  2. replays the 5m history: at each candle, classifies the zone reaction; when a
     confirmed long zone event occurs (support_bounce/breakout/breakout_retest/
     reclaim), records a level_touches row under the CANONICAL zone-event fingerprint
     name (+ zone_id)
  3. measures each touch's reaction REACTION_WINDOW candles later -> level_reactions
  4. aggregates -> level_fingerprints once per (pair, 5m, event_type)

Result: zone-event signals gain real per-coin reaction history, so a `zone_breakout`
signal resolves get_fingerprint(...) instead of orphaning (the ETH breakout bug).

Usage:
  bin/python scripts/backfill_cointopography.py [--limit 6000] [--pair ETH/USDT]
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np

from event_pipeline.key_levels import (
    classify_latest_reaction,
    detect_key_levels,
    discover_pair_frames,
    normalize_ohlcv,
    persist_zones,
    zone_id_for,
)
from event_pipeline.market_structure import registry
from event_pipeline.market_structure.fingerprint import (
    REACTION_WINDOW,
    _update_fingerprint,
    classify_outcome,
)
from event_pipeline.market_structure.schema import ensure_schema, open_db, transaction

DATA_DIR = REPO_ROOT / "user_data" / "data" / "binanceus"
DB_PATH = REPO_ROOT / "user_data" / "agent" / "market_structure.sqlite"


def feather_pairs(data_dir: Path) -> list[str]:
    pairs = []
    for path in sorted(data_dir.glob("*_USDT-5m.feather")):
        sym = path.name.split("_USDT-5m.feather")[0]
        pairs.append(f"{sym}/USDT")
    return pairs


def backfill_pair(conn, pair: str, limit: int) -> dict:
    frames = discover_pair_frames(DATA_DIR, pair)
    if "5m" not in frames or frames["5m"].empty:
        return {"pair": pair, "zones": 0, "touches": 0, "reactions": 0, "skipped": "no_5m"}

    book = detect_key_levels(pair, frames, minimum_reactions=2, max_levels=24)
    zones = book.get("levels", [])
    n_zones = persist_zones(conn, pair, book)
    if not zones:
        return {"pair": pair, "zones": 0, "touches": 0, "reactions": 0}

    frame = normalize_ohlcv(frames["5m"])
    if limit and len(frame) > limit:
        frame = frame.iloc[-limit:].reset_index(drop=True)
    # Epoch seconds, robust to ms/us/ns datetime resolution (feathers are datetime64[ms]).
    ts = frame["date"].dt.tz_localize(None).to_numpy().astype("datetime64[s]").astype("int64")
    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    close = frame["close"].to_numpy(dtype=float)
    atr = (frame["high"] - frame["low"]).rolling(14, min_periods=3).mean().to_numpy()
    n = len(frame)

    now = int(time.time())
    touch_rows: list[tuple] = []
    reaction_rows: list[tuple] = []
    touched_events: set[str] = set()

    # Replay: classify the zone reaction at each candle using a small tail window.
    for i in range(8, n - REACTION_WINDOW):
        window = frame.iloc[i - 8 : i + 1]
        reaction = classify_latest_reaction(window, zones)
        if not reaction.get("confirmed") or reaction.get("direction") != "long":
            continue
        event_type = registry.normalize_event_type(reaction.get("state", ""))
        if event_type not in registry.ZONE_LONG_FINGERPRINTS:
            continue
        center = float(reaction.get("level_price") or 0.0)
        zid = zone_id_for(pair, center)
        touch_ts = int(ts[i])
        touch_id = f"zt-{zid}-{touch_ts}-{event_type}"
        conviction = float(reaction.get("conviction") or 0.0)
        touch_rows.append((
            touch_id, pair, "5m", event_type, center, touch_ts,
            float(close[i]), "none", 1.0, "unknown", conviction, zid, now,
        ))
        touched_events.add(event_type)

        # Measure the reaction REACTION_WINDOW candles later.
        atr_val = float(atr[i]) if not np.isnan(atr[i]) else 1e-6
        outcome = classify_outcome(
            float(close[i]),
            high[i + 1 : i + 1 + REACTION_WINDOW],
            low[i + 1 : i + 1 + REACTION_WINDOW],
            close[i + 1 : i + 1 + REACTION_WINDOW],
            atr_val,
            center,
        )
        if outcome is not None:
            reaction_rows.append((
                touch_id, outcome.outcome, outcome.max_up_pct, outcome.max_down_pct,
                outcome.close_3_delta_pct, outcome.atr_intensity,
                outcome.follow_through_candles, outcome.measured_at,
                outcome.max_up_close_pct, outcome.max_down_close_pct,
            ))

    # Bulk write touches + reactions, then aggregate fingerprints once per event.
    with transaction(conn):
        if touch_rows:
            conn.executemany(
                """
                INSERT OR IGNORE INTO level_touches
                  (touch_id, pair, timeframe, level_type, level_value, touch_ts,
                   close_at_touch, candle_pattern, volume_ratio, regime,
                   zone_strength_score, zone_id, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                touch_rows,
            )
        if reaction_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO level_reactions
                  (touch_id, outcome, max_up_pct, max_down_pct,
                   close_3_delta_pct, atr_intensity, follow_through_candles, measured_at,
                   max_up_close_pct, max_down_close_pct)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                """,
                reaction_rows,
            )
    for event_type in touched_events:
        _update_fingerprint(conn, pair, "5m", event_type)

    return {
        "pair": pair, "zones": n_zones,
        "touches": len(touch_rows), "reactions": len(reaction_rows),
        "events": sorted(touched_events),
    }


def reaggregate_regime_fingerprints(conn, pairs: list[str]) -> int:
    """Re-aggregate level_fingerprints_regime for all (pair, timeframe, level_type) tuples
    in the existing level_touches / level_reactions data.

    This is a READ-ONLY-on-signals operation: it only writes to
    level_fingerprints and level_fingerprints_regime aggregate tables,
    never touches pending_signals.

    Safe to run with live auto-trading on.  Idempotent.
    """
    # Find every distinct (pair, timeframe, level_type) that has reactions.
    rows = conn.execute(
        """
        SELECT DISTINCT t.pair, t.timeframe, t.level_type
        FROM level_reactions r
        JOIN level_touches t ON t.touch_id = r.touch_id
        ORDER BY t.pair, t.timeframe, t.level_type
        """
    ).fetchall()
    n = 0
    for row in rows:
        _update_fingerprint(conn, row["pair"], row["timeframe"], row["level_type"])
        n += 1
    return n


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill cointopography + zone fingerprints")
    parser.add_argument("--limit", type=int, default=6000, help="max recent 5m candles to replay per pair")
    parser.add_argument("--pair", action="append", help="restrict to specific pair(s), e.g. ETH/USDT")
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument(
        "--reaggregate-regime",
        action="store_true",
        help=(
            "Skip the full backfill; instead re-aggregate level_fingerprints_regime "
            "from existing level_touches/level_reactions data (safe with live auto on)."
        ),
    )
    args = parser.parse_args()

    conn = open_db(args.db)
    ensure_schema(conn)

    if args.reaggregate_regime:
        print("Re-aggregating regime fingerprints from existing reaction data …")
        t0 = time.time()
        n = reaggregate_regime_fingerprints(conn, args.pair or [])
        conn.close()
        print(f"DONE in {time.time()-t0:.1f}s — updated {n} (pair, timeframe, level_type) contexts")
        return 0

    pairs = args.pair or feather_pairs(DATA_DIR)
    print(f"backfilling {len(pairs)} pair(s), limit={args.limit}")
    totals = {"zones": 0, "touches": 0, "reactions": 0}
    t0 = time.time()
    for pair in pairs:
        try:
            r = backfill_pair(conn, pair, args.limit)
        except Exception as exc:
            print(f"  {pair}: ERROR {exc}")
            continue
        totals["zones"] += r.get("zones", 0)
        totals["touches"] += r.get("touches", 0)
        totals["reactions"] += r.get("reactions", 0)
        print(f"  {pair}: zones={r.get('zones',0)} touches={r.get('touches',0)} "
              f"reactions={r.get('reactions',0)} events={r.get('events', r.get('skipped',''))}")
    conn.close()
    print(f"DONE in {time.time()-t0:.1f}s — zones={totals['zones']} "
          f"touches={totals['touches']} reactions={totals['reactions']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
