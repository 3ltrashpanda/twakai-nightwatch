#!/usr/bin/env python3
"""Key level scanner — detect S/R zones and write pending_signals for confirmed reactions.

Can run as a long-running daemon (default) or as a oneshot for systemd timer use:
    python run_key_level_scanner.py --once
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.key_levels import detect_key_levels, discover_pair_frames


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="ascii",
    )
    temporary.replace(path)


def generate_signals(confirmed_books: list[dict], db_path: Path) -> int:
    """Write pending_signals for confirmed long zones AND record the zone reaction
    as a fingerprint touch.

    The touch (level_touches row, keyed by the canonical zone-event fingerprint +
    zone_id) is what lets cointopography zone events accrue reaction history through
    the same machinery as indicator fingerprints — so a `zone_breakout` signal can
    later resolve `get_fingerprint(pair, tf, 'zone_breakout')` instead of orphaning.
    """
    if not confirmed_books or not db_path.exists():
        return 0
    try:
        from event_pipeline.market_structure.schema import ensure_schema, open_db, transaction
        from event_pipeline.market_structure import registry
    except ImportError:
        return 0
    conn = open_db(db_path)
    ensure_schema(conn)
    now = int(time.time())
    inserted = 0
    for book in confirmed_books:
        c = book.get("confirmation", {})
        if not c.get("confirmed") or c.get("direction") != "long":
            continue
        state_label = c.get("state", "none")
        event_type = registry.normalize_event_type(state_label)
        if event_type not in registry.ZONE_LONG_FINGERPRINTS:
            continue
        pair = book["pair"]
        sym = pair.replace("/", "")
        conviction = float(c.get("conviction", 0.0))
        center = float(c.get("level_price") or 0.0)
        # Reaction candle time (align to 5m boundary so the live worker can measure it).
        touch_ts = int(book.get("market_data_at") or now) // 300 * 300
        current_price = float(book.get("current_price") or center)
        zone_id = f"{sym}-{center:.6g}" if center else f"{sym}-{state_label}"
        reactions = c.get("reactions", {}) if isinstance(c.get("reactions"), dict) else {}
        regime = str(reactions.get("regime", "unknown"))
        vol_ratio = float(reactions.get("volume_ratio", 1.0) or 1.0)
        # Deterministic touch_id → re-scans of the same reaction candle are idempotent.
        touch_id = f"zt-{zone_id}-{touch_ts}-{event_type}"
        signal_id = f"kl-{sym}-{now}-{event_type}"
        try:
            with transaction(conn):
                # 1) Record the zone reaction as a fingerprint touch (bridge).
                conn.execute(
                    """
                    INSERT OR IGNORE INTO level_touches
                      (touch_id, pair, timeframe, level_type, level_value, touch_ts,
                       close_at_touch, candle_pattern, volume_ratio, regime,
                       zone_strength_score, zone_id, created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (touch_id, pair, "5m", event_type, center, touch_ts,
                     current_price, "none", vol_ratio, regime,
                     conviction, zone_id, now),
                )
                # 2) Queue the signal with a self-describing record envelope.
                conn.execute(
                    """
                    INSERT OR IGNORE INTO pending_signals
                      (signal_id, pair, timeframe, direction, confidence,
                       level_type, entry_type, generated_at,
                       source, event_type, confidence_kind, zone_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (signal_id, pair, "5m", "long", conviction,
                     event_type, "zone_reaction", now,
                     registry.SOURCE_COINTOPOGRAPHY, event_type,
                     registry.CONF_ZONE_CONVICTION, zone_id),
                )
            inserted += 1
        except Exception:
            pass
    conn.close()
    return inserted


def persist_all_zones(books: list[dict], db_path: Path) -> int:
    """Persist the cointopography map (liquidity_zones) for every evaluated pair."""
    if not books or not db_path.exists():
        return 0
    try:
        from event_pipeline.market_structure.schema import ensure_schema, open_db
        from event_pipeline.key_levels import persist_zones
    except ImportError:
        return 0
    conn = open_db(db_path)
    ensure_schema(conn)
    total = 0
    for book in books:
        if not book.get("coverage"):
            continue
        try:
            total += persist_zones(conn, book["pair"], book)
        except Exception:
            pass
    conn.close()
    return total


def scan(args: argparse.Namespace) -> dict:
    competition = read_json(args.competition_config)
    eligible_symbols = set(competition.get("eligible_symbols", []))
    local_symbols = {
        path.name.split("_USDT-", 1)[0]
        for path in args.data_dir.glob("*_USDT-*.feather")
    }
    symbols = sorted(eligible_symbols | local_symbols)

    def evaluate(symbol: str) -> dict:
        pair = f"{symbol}/USDT"
        frames = discover_pair_frames(args.data_dir, pair)
        if not frames:
            return {
                "pair": pair,
                "competition_eligible": symbol in eligible_symbols,
                "generated_at": int(time.time()),
                "market_data_at": 0,
                "current_price": None,
                "coverage": {},
                "level_count": 0,
                "levels": [],
                "confirmation": {
                    "state": "data_unavailable",
                    "confirmed": False,
                    "conviction": 0.0,
                },
            }
        book = detect_key_levels(
            pair,
            frames,
            minimum_reactions=args.minimum_reactions,
            max_levels=args.max_levels,
        )
        book["competition_eligible"] = symbol in eligible_symbols
        return book

    with ThreadPoolExecutor(max_workers=max(1, min(args.threads, 32))) as executor:
        books = list(executor.map(evaluate, symbols))
    books.sort(
        key=lambda row: (
            not row["confirmation"].get("confirmed", False),
            -float(row["confirmation"].get("conviction", 0.0)),
            row["pair"],
        )
    )
    available = [row for row in books if row["coverage"]]
    eligible_available = [
        row for row in available if row.get("competition_eligible", False)
    ]
    confirmed = [row for row in available if row["confirmation"].get("confirmed")]
    return {
        "skill": "multi_timeframe_key_levels",
        "generated_at": int(time.time()),
        "timeframes": ["1w", "1d", "4h", "1h", "5m"],
        "eligible_count": len(eligible_symbols),
        "tracked_count": len(symbols),
        "evaluated_count": len(available),
        "eligible_evaluated_count": len(eligible_available),
        "missing_count": len(eligible_symbols) - len(eligible_available),
        "confirmed_count": len(confirmed),
        "threads": args.threads,
        "pairs": books,
        "direct_trade_trigger": False,
        "_confirmed_books": confirmed,   # consumed locally, not written to JSON
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Detect key S/R zones and queue pending signals.")
    parser.add_argument("--interval", type=int, default=300)
    parser.add_argument("--once", action="store_true", help="Run once and exit (for systemd timer)")
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--minimum-reactions", type=int, default=2)
    parser.add_argument("--max-levels", type=int, default=24)
    parser.add_argument("--no-signals", action="store_true", help="Skip writing pending_signals to SQLite")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=REPO_ROOT / "user_data/data/binanceus",
    )
    parser.add_argument(
        "--competition-config",
        type=Path,
        default=REPO_ROOT / "user_data/signals/competition.json",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=REPO_ROOT / "user_data/signals/key_levels.json",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=REPO_ROOT / "user_data/agent/market_structure.sqlite",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    while True:
        payload = scan(args)
        confirmed = payload.pop("_confirmed_books", [])
        write_json(args.output, payload)

        sig_count = 0
        zone_count = 0
        if not args.no_signals:
            sig_count = generate_signals(confirmed, args.db)
            zone_count = persist_all_zones(payload.get("pairs", []), args.db)

        print(
            json.dumps(
                {
                    "generated_at": payload["generated_at"],
                    "eligible_count": payload["eligible_count"],
                    "tracked_count": payload["tracked_count"],
                    "evaluated_count": payload["evaluated_count"],
                    "confirmed_count": payload["confirmed_count"],
                    "signals_queued": sig_count,
                    "zones_persisted": zone_count,
                },
                separators=(",", ":"),
            ),
            flush=True,
        )
        if args.once:
            return 0
        time.sleep(max(30, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
