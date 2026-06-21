#!/usr/bin/env python3
"""
Ongoing fingerprint + cointopography rebuild across ALL timeframes.

The live market-data worker computes touches/reactions/fingerprints for every
closed candle on every enabled timeframe (1m,5m,15m,1h,1d,1w). This job bootstraps
and periodically refreshes the same intelligence from the *full backfilled
history* so the map and the per-(pair,timeframe,level_type) fingerprints reflect
all of the data, not just what has streamed since the worker last started.

Two phases:
  1. Cointopography map + 5m zone-event replay (detect_key_levels uses the
     multi-timeframe feathers, so the map itself is computed from all data).
  2. Re-aggregate level_fingerprints / level_fingerprints_regime for EVERY
     distinct (pair, timeframe, level_type) present in level_touches —
     i.e. across all timeframes, including 1m/1d/1w.

Read-only on signals (only writes zone/touch/reaction/fingerprint aggregate
tables); safe to run on a timer with live auto-trading on.

Usage:
  bin/python scripts/run_ingest_rebuild.py [--limit 20000] [--pair BTC/USDT] [--map-only|--aggregate-only]
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.market_structure.schema import open_db, ensure_schema
from scripts.backfill_cointopography import (
    DB_PATH, DATA_DIR, backfill_pair, feather_pairs, reaggregate_regime_fingerprints,
)


def main() -> int:
    ap = argparse.ArgumentParser(description="Rebuild fingerprints + cointopography across all timeframes.")
    ap.add_argument("--limit", type=int, default=20000, help="max recent 5m candles to replay per pair")
    ap.add_argument("--pair", action="append", help="restrict to pair(s)")
    ap.add_argument("--map-only", action="store_true", help="only zone detection + 5m replay")
    ap.add_argument("--aggregate-only", action="store_true", help="only re-aggregate all-timeframe fingerprints")
    args = ap.parse_args()

    conn = open_db(DB_PATH)
    ensure_schema(conn)
    pairs = args.pair or feather_pairs(DATA_DIR)
    t0 = time.time()
    z = t = r = 0

    if not args.aggregate_only:
        for pair in pairs:
            try:
                res = backfill_pair(conn, pair, args.limit)
            except Exception as exc:
                print(f"rebuild: {pair} MAP ERROR {exc}", flush=True)
                continue
            z += res.get("zones", 0); t += res.get("touches", 0); r += res.get("reactions", 0)
            print(f"rebuild: {pair:11} zones={res.get('zones',0)} "
                  f"touches={res.get('touches',0)} reactions={res.get('reactions',0)}", flush=True)

    n_fp = 0
    if not args.map_only:
        # Aggregate fingerprints for EVERY (pair, timeframe, level_type) — all timeframes.
        n_fp = reaggregate_regime_fingerprints(conn, pairs)
        print(f"rebuild: re-aggregated {n_fp} (pair,timeframe,level_type) fingerprint contexts", flush=True)

    conn.close()
    print(f"rebuild: DONE in {time.time()-t0:.0f}s — "
          f"zones={z} touches={t} reactions={r} fingerprint_contexts={n_fp}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
