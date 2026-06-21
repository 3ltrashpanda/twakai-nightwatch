#!/usr/bin/env python3
"""Standalone unit-check for the market-data worker shard assignment.

Proves the Phase-1 sharding hard constraints from
docs/architecture-tiered-sharded.md without touching the live sqlite or any
running service:

  1. With --shard-count N the shards partition all enabled pairs with NO
     overlap and NO gaps (every pair assigned to exactly one shard).
  2. All timeframes for a pair stay together on the same shard.
  3. Omitting the shard args returns the full enabled (pair,tf) list unchanged
     (order preserved) -- i.e. a pure no-op for the running systemd worker.

Exit 0 on success, 1 on any violation. Uses a synthetic watch list by default
so it never reads the live DB; pass --from-db to additionally validate against
the real enabled pairs.

Usage:
  python scripts/check_shard_partition.py [--shard-count 4] [--from-db]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.run_market_data_worker import (  # noqa: E402
    filter_watch_list,
    pair_in_shard,
)

TIMEFRAMES = ["1m", "5m", "15m", "1h", "1d", "1w"]

# Synthetic enabled-pair universe (independent of the live DB).
SYNTH_PAIRS = [
    "AAVE/USDT", "ADA/USDT", "ATOM/USDT", "AVAX/USDT", "AXS/USDT", "BCH/USDT",
    "BNB/USDT", "BTC/USDT", "CAKE/USDT", "COMP/USDT", "DOGE/USDT", "DOT/USDT",
    "ETC/USDT", "ETH/USDT", "FET/USDT", "HBAR/USDT", "LINK/USDT", "LTC/USDT",
    "NEAR/USDT", "PEPE/USDT", "SOL/USDT", "SUI/USDT", "TRX/USDT", "UNI/USDT",
    "XLM/USDT", "XRP/USDT", "YFI/USDT", "ZEC/USDT",
]


def build_watch(pairs: list[str]) -> list[tuple[str, str]]:
    return [(p, tf) for p in pairs for tf in TIMEFRAMES]


def check(watch: list[tuple[str, str]], shard_count: int, label: str) -> bool:
    ok = True
    all_pairs = sorted({p for p, _ in watch})

    # --- 1. no-op when args omitted -------------------------------------
    noop = filter_watch_list(watch)
    if noop != watch:
        print(f"[{label}] FAIL: omitting shard args changed the list")
        ok = False
    else:
        print(f"[{label}] PASS: no shard args -> full list unchanged "
              f"({len(watch)} (pair,tf) rows)")

    # --- 2. partition: overlap + gaps -----------------------------------
    seen_pairs: dict[str, int] = {}
    shard_sizes = []
    for s in range(shard_count):
        shard = filter_watch_list(watch, shard_index=s, shard_count=shard_count)
        shard_pairs = sorted({p for p, _ in shard})
        shard_sizes.append(len(shard_pairs))

        # 3. all timeframes together for each pair in this shard
        for p in shard_pairs:
            tfs_here = sorted(tf for pp, tf in shard if pp == p)
            tfs_all = sorted(tf for pp, tf in watch if pp == p)
            if tfs_here != tfs_all:
                print(f"[{label}] FAIL: pair {p} split across shards "
                      f"(shard {s} has {tfs_here}, expected {tfs_all})")
                ok = False

        for p in shard_pairs:
            if p in seen_pairs:
                print(f"[{label}] FAIL: overlap -- {p} on shard "
                      f"{seen_pairs[p]} and {s}")
                ok = False
            seen_pairs[p] = s

    missing = [p for p in all_pairs if p not in seen_pairs]
    if missing:
        print(f"[{label}] FAIL: gap -- pairs assigned to no shard: {missing}")
        ok = False

    if len(seen_pairs) == len(all_pairs) and not missing:
        print(f"[{label}] PASS: {len(all_pairs)} pairs partitioned across "
              f"{shard_count} shards, no overlap/gaps "
              f"(pairs/shard={shard_sizes})")

    # --- balance: round-robin shards differ by at most 1 pair ------------
    if shard_sizes and (max(shard_sizes) - min(shard_sizes)) <= 1:
        print(f"[{label}] PASS: balanced (pairs/shard={shard_sizes}, spread<=1)")
    else:
        print(f"[{label}] FAIL: unbalanced shards {shard_sizes}")
        ok = False

    # --- determinism sanity: pair_in_shard is stable --------------------
    for p in all_pairs[:3]:
        assigned = [s for s in range(shard_count)
                    if pair_in_shard(p, s, shard_count, all_pairs)]
        if len(assigned) != 1:
            print(f"[{label}] FAIL: {p} maps to {len(assigned)} shards "
                  f"(expected exactly 1)")
            ok = False

    # --- explicit --pairs allow-list ------------------------------------
    subset = filter_watch_list(watch, pairs=["BTC/USDT", "ETH/USDT"])
    subset_pairs = sorted({p for p, _ in subset})
    if subset_pairs != ["BTC/USDT", "ETH/USDT"]:
        print(f"[{label}] FAIL: --pairs allow-list returned {subset_pairs}")
        ok = False
    else:
        print(f"[{label}] PASS: --pairs allow-list -> {subset_pairs}")

    return ok


def main() -> int:
    ap = argparse.ArgumentParser(description="Worker shard-partition unit-check")
    ap.add_argument("--shard-count", type=int, default=4)
    ap.add_argument("--from-db", action="store_true",
                    help="Also validate against the live enabled pairs (read-only).")
    args = ap.parse_args()

    ok = check(build_watch(SYNTH_PAIRS), args.shard_count, "synthetic")

    if args.from_db:
        from event_pipeline.market_structure.schema import open_db
        db_path = REPO_ROOT / "user_data" / "agent" / "market_structure.sqlite"
        conn = open_db(db_path)
        try:
            rows = conn.execute(
                "SELECT pair, timeframe FROM market_watch_config WHERE enabled=1"
            ).fetchall()
            db_watch = [(r["pair"], r["timeframe"]) for r in rows]
        finally:
            conn.close()
        ok = check(db_watch, args.shard_count, "live-db") and ok

    print("\nRESULT:", "ALL CHECKS PASSED" if ok else "FAILURES DETECTED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
