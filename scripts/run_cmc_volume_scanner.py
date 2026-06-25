#!/usr/bin/env python
"""Always-on CMC volume + trade-velocity scanner — catch tokens BEFORE they move.

Separate from the normal touch/zone pipeline. Every tick it:
  1. Pulls CoinMarketCap quotes (batched, ~1 credit / 100 symbols) for the approved
     universe + watchlist: price, 24h volume, 24h volume-change, 1h/24h price-change.
  2. Derives a real-time *volume velocity* = Δ(24h volume) since the previous tick,
     normalised per minute — the closest CMC proxy to trades/min. A surge here means
     fresh money is arriving NOW, usually before price has run.
  3. Scores each token for a pre-move setup (volume accelerating while price is still
     quiet) and ranks them.
  4. When a volume surge COINCIDES with a statistically bullish fingerprint for that
     pair, it queues a pending_signal (source=cmc_volume_scanner) so the SOLE
     night-watch dispatcher routes it through the full AI + risk gate — this scanner
     never trades directly.
  5. Onboards watchlist pairs we have no Binance feed for (BEAT/SKYAI/EDGE) by building
     a 5m candle from the CMC price each tick, and periodically triggers a scoped
     re-fingerprint so new/under-covered tokens get mapped properly.

Writes user_data/signals/cmc_volume_scanner.json for the UI. Best-effort: never raises
into the timer; prints a one-line summary and exits.

Usage:  bin/python scripts/run_cmc_volume_scanner.py [--once] [--no-onboard]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

DB_PATH = REPO_ROOT / "user_data" / "agent" / "market_structure.sqlite"
COMP_PATH = REPO_ROOT / "user_data" / "signals" / "competition.json"
WATCHLIST_PATH = REPO_ROOT / "user_data" / "signals" / "scanner_watchlist.json"
OUT_PATH = REPO_ROOT / "user_data" / "signals" / "cmc_volume_scanner.json"
STATE_PATH = REPO_ROOT / "user_data" / "signals" / "cmc_volume_scanner_state.json"

CMC_QUOTES_URL = "https://pro-api.coinmarketcap.com/v1/cryptocurrency/quotes/latest"
CMC_TIMEOUT = 12

# Scoring / gating thresholds — tuned to flag accumulation, not chase blow-off tops.
VOL_CHANGE_FLOOR = 25.0    # min 24h volume-change % to even consider a token
VELOCITY_Z_FLOOR = 0.0     # per-minute volume velocity must be positive (rising)
PRICE_QUIET_BAND = 6.0     # |24h price move| under this = "still quiet" (pre-move bonus)
DUMP_GUARD_1H = -1.5       # skip anything dropping more than this in the last hour
QUEUE_SCORE_FLOOR = 0.55   # only queue a signal at/above this composite score
QUEUE_MIN_FP_SAMPLES = 20  # bullish fingerprint must have at least this many samples
REFINGERPRINT_EVERY_S = 1800   # re-map under-covered/new pairs at most this often
UNDERCOVERED_FP_MAX = 20       # pairs with fewer fingerprints than this get re-mapped

# Stablecoins / wrapped pegs — huge volume churn but never a directional setup; excluded.
_STABLES = {
    "USDT", "USDC", "USDD", "TUSD", "FDUSD", "DAI", "FRAX", "USDF", "LISUSD", "XAUT",
    "PYUSD", "GUSD", "USDP", "BUSD", "EURT", "USDE", "CRVUSD", "USTC", "GWEI",
}
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{1,15}$")   # CMC symbols are ASCII alnum; skip junk


def _log(msg: str) -> None:
    print(f"cmc-volume-scanner: {msg}", flush=True)


def _cmc_key() -> str:
    k = os.environ.get("CMC_API_KEY", "")
    if k:
        return k
    try:
        for line in (REPO_ROOT / ".env").read_text(encoding="utf-8").splitlines():
            if line.startswith("CMC_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _universe() -> list[str]:
    """Approved symbols (competition.json) plus the priority watchlist."""
    comp = _read_json(COMP_PATH, {})
    syms = {str(s).upper().strip() for s in comp.get("eligible_symbols", []) if str(s).strip()}
    wl = _read_json(WATCHLIST_PATH, {})
    syms |= {str(s).upper().strip() for s in wl.get("symbols", []) if str(s).strip()}
    syms -= _STABLES
    # Keep only well-formed ASCII symbols (a stray unicode name breaks the URL encode).
    return sorted(s for s in syms if _SYMBOL_RE.match(s))


def _cmc_quotes(symbols: list[str], key: str) -> dict:
    """Batched CMC quotes. Returns {SYMBOL: {price, vol24h, vol_change_24h, chg_1h, chg_24h}}."""
    out: dict = {}
    for i in range(0, len(symbols), 100):          # CMC allows up to ~120 symbols/call
        chunk = symbols[i : i + 100]
        qs = urllib.parse.urlencode({"symbol": ",".join(chunk), "convert": "USD"})
        url = f"{CMC_QUOTES_URL}?{qs}"
        req = urllib.request.Request(
            url, headers={"X-CMC_PRO_API_KEY": key, "Accept": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=CMC_TIMEOUT) as r:  # noqa: S310
                data = json.loads(r.read())
        except Exception as exc:  # noqa: BLE001
            _log(f"CMC call failed for chunk {i//100}: {exc}")
            continue
        for sym, entry in (data.get("data") or {}).items():
            # CMC can return a list when a symbol maps to several listings — take the
            # highest-volume one so we track the real market, not a dead fork.
            cand = entry if isinstance(entry, list) else [entry]
            best = None
            for c in cand:
                q = (c.get("quote") or {}).get("USD") or {}
                if best is None or (q.get("volume_24h") or 0) > best[1]:
                    best = (q, q.get("volume_24h") or 0)
            if not best:
                continue
            q = best[0]
            out[sym.upper()] = {
                "price": q.get("price"),
                "vol24h": q.get("volume_24h") or 0.0,
                "vol_change_24h": q.get("volume_change_24h"),
                "chg_1h": q.get("percent_change_1h"),
                "chg_24h": q.get("percent_change_24h"),
            }
    return out


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _pair_bullish_edge(conn, pair: str) -> dict:
    """Aggregate this pair's fingerprint directional edge across all level types.

    Returns {edge: -1..+1, samples: int, bullish: bool}. Positive edge = the pair has
    historically reacted up at its levels.
    """
    row = conn.execute(
        """
        SELECT COALESCE(SUM(bounce_bullish_count + breakout_bullish_count), 0),
               COALESCE(SUM(bounce_bearish_count + breakout_bearish_count), 0),
               COALESCE(SUM(sample_count), 0)
        FROM level_fingerprints WHERE pair = ?
        """,
        (pair,),
    ).fetchone()
    bull, bear, samples = int(row[0]), int(row[1]), int(row[2])
    directional = bull + bear
    edge = ((bull - bear) / directional) if directional else 0.0
    return {"edge": round(edge, 3), "samples": samples,
            "bullish": edge > 0.10 and samples >= QUEUE_MIN_FP_SAMPLES}


def _is_peg(sym: str, q: dict) -> bool:
    """Generic stablecoin/peg guard: a *USD-suffixed symbol that barely moves is a peg,
    not a setup — catches XUSD/DUSD/etc. without maintaining an exhaustive list."""
    return (sym in _STABLES
            or (sym.endswith("USD") and len(sym) >= 4 and abs(q.get("chg_24h") or 0.0) < 1.0))


def _score(sym: str, q: dict, velocity_per_min: float, vel_norm: float) -> float:
    """Composite pre-move score 0..1. Rewards rising volume while price is still quiet,
    with a kicker for a live volume-velocity spike; guards against tokens already dumping."""
    if _is_peg(sym, q):
        return 0.0
    if q.get("chg_1h") is not None and q["chg_1h"] < DUMP_GUARD_1H:
        return 0.0
    vol_change = q.get("vol_change_24h") or 0.0
    if vol_change < VOL_CHANGE_FLOOR and vel_norm <= 0:
        return 0.0
    vol_surge = _clamp(vol_change / 120.0)                 # 120% vol change -> 1.0
    chg_24h = abs(q.get("chg_24h") or 0.0)
    price_quiet = 1.0 - _clamp(chg_24h / PRICE_QUIET_BAND)  # flat 24h price -> 1.0 (pre-move)
    velocity_kick = _clamp(vel_norm)                        # normalised live volume velocity
    # Weight: volume is the lead signal; quiet price + live velocity refine it.
    return round(_clamp(0.55 * vol_surge + 0.20 * price_quiet + 0.25 * velocity_kick), 4)


def _queue_signal(conn, pair: str, score: float, edge: dict, q: dict, bucket: int) -> bool:
    """Write an idempotent pending_signal for the dispatcher (long-only). Returns True if new."""
    from event_pipeline.market_structure.schema import transaction
    signal_id = f"cmcvol-{pair.replace('/', '')}-{bucket}"
    conf = round(_clamp(0.55 + 0.4 * (score - QUEUE_SCORE_FLOOR) + 0.15 * edge["edge"]), 4)
    reason = (f"cmc_volume_surge:volchg={q.get('vol_change_24h'):.0f}%"
              f":chg1h={q.get('chg_1h'):.2f}:fp_edge={edge['edge']:+.2f}")
    try:
        with transaction(conn):
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO pending_signals
                  (signal_id, pair, timeframe, direction, confidence,
                   level_type, entry_type, reason_codes, generated_at, source)
                VALUES (?, ?, '5m', 'long', ?, 'volume_surge', 'cmc_volume', ?, ?, 'cmc_volume_scanner')
                """,
                (signal_id, pair, conf, reason, bucket),
            )
        return cur.rowcount > 0
    except Exception as exc:  # noqa: BLE001
        _log(f"queue failed {pair}: {exc}")
        return False


def _needs_cmc_feed(conn, pair: str, now: int) -> bool:
    """True when a pair has no real (volume-bearing) Binance candle in the last hour —
    i.e. it is not on the WS feed and must be fed from CMC."""
    row = conn.execute(
        "SELECT MAX(ts) FROM candles WHERE pair=? AND volume>0", (pair,)
    ).fetchone()
    last = int(row[0]) if row and row[0] else 0
    return (now - last) > 3600


def _onboard_candle(conn, pair: str, price: float, bucket: int) -> None:
    """Build/extend a 5m candle from the CMC spot price for pairs with no Binance feed."""
    if not price or price <= 0:
        return
    row = conn.execute(
        "SELECT 1 FROM candles WHERE pair=? AND timeframe='5m' AND ts=?", (pair, bucket)
    ).fetchone()
    if row:
        conn.execute(
            "UPDATE candles SET high=MAX(high,?), low=MIN(low,?), close=? "
            "WHERE pair=? AND timeframe='5m' AND ts=?", (price, price, price, pair, bucket))
    else:
        conn.execute(
            "INSERT OR IGNORE INTO candles (pair,timeframe,ts,open,high,low,close,volume) "
            "VALUES (?,?,?,?,?,?,?,0)", (pair, "5m", bucket, price, price, price, price))


def _maybe_refingerprint(conn, state: dict, onboarded: list[str]) -> list[str]:
    """Periodically re-map under-covered + newly onboarded pairs so the fingerprint engine
    reflects them. Scoped + throttled so it never stampedes the rebuild."""
    now = int(time.time())
    if now - int(state.get("last_refingerprint", 0)) < REFINGERPRINT_EVERY_S:
        return []
    under = [
        r[0] for r in conn.execute(
            """
            SELECT c.pair FROM candles c
            GROUP BY c.pair
            HAVING COUNT(DISTINCT c.ts) > 300
               AND (SELECT COUNT(*) FROM level_fingerprints f WHERE f.pair=c.pair) < ?
            """,
            (UNDERCOVERED_FP_MAX,),
        ).fetchall()
    ]
    targets = sorted(set(under) | set(onboarded))[:6]    # cap per pass
    if not targets:
        return []
    # Full rebuild (replay + aggregation) so under-covered/new pairs get real
    # level_fingerprints — --map-only would only refresh zones and leave fp empty.
    args = ["bin/python", "scripts/run_ingest_rebuild.py"]
    for p in targets:
        args += ["--pair", p]
    try:
        subprocess.Popen(args, cwd=str(REPO_ROOT),  # noqa: S603 — fire-and-forget re-map
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        state["last_refingerprint"] = now
    except Exception as exc:  # noqa: BLE001
        _log(f"re-fingerprint spawn failed: {exc}")
    return targets


def main() -> int:
    ap = argparse.ArgumentParser(description="CMC volume + velocity scanner")
    ap.add_argument("--no-onboard", action="store_true", help="skip watchlist candle onboarding")
    ap.add_argument("--once", action="store_true", help="(default) single pass")
    args = ap.parse_args()

    key = _cmc_key()
    if not key:
        _log("no CMC_API_KEY — cannot scan")
        return 0
    if not DB_PATH.exists():
        _log("market_structure.sqlite missing")
        return 0

    symbols = _universe()
    quotes = _cmc_quotes(symbols, key)
    if not quotes:
        _log("no quotes returned")
        return 0

    state = _read_json(STATE_PATH, {})
    prev_vol = state.get("vol24h", {})            # {SYMBOL: [vol24h, ts]}
    now = int(time.time())
    bucket = now - (now % 300)                    # 5m bucket

    from event_pipeline.market_structure.schema import open_db
    conn = open_db(DB_PATH)

    watch = {str(s).upper() for s in _read_json(WATCHLIST_PATH, {}).get("symbols", [])}

    ranked: list[dict] = []
    new_vol: dict = {}
    onboarded: list[str] = []
    queued = 0

    for sym, q in quotes.items():
        pair = f"{sym}/USDT"
        vol24h = float(q.get("vol24h") or 0.0)
        new_vol[sym] = [vol24h, now]
        # Live volume velocity = Δ(24h volume) per minute since the last tick.
        velocity = 0.0
        vel_norm = 0.0
        if sym in prev_vol:
            pv, pts = prev_vol[sym][0], prev_vol[sym][1]
            mins = max(1.0, (now - pts) / 60.0)
            velocity = (vol24h - float(pv)) / mins
            # Normalise against the token's own average minute volume (vol24h/1440).
            avg_min = max(1.0, vol24h / 1440.0)
            vel_norm = _clamp(velocity / (avg_min * 4.0))   # 4x average-minute pace -> 1.0

        # Onboarding: keep building a CMC-sourced 5m candle each tick for watchlist pairs
        # that have no live Binance feed, so their history grows until fingerprintable.
        if not args.no_onboard and sym in watch and _needs_cmc_feed(conn, pair, now):
            _onboard_candle(conn, pair, q.get("price"), bucket)
            onboarded.append(pair)

        score = _score(sym, q, velocity, vel_norm)
        edge = _pair_bullish_edge(conn, pair)
        row = {
            "pair": pair, "score": score,
            "vol_change_24h": q.get("vol_change_24h"),
            "vol_velocity_per_min": round(velocity, 2), "vel_norm": round(vel_norm, 3),
            "chg_1h": q.get("chg_1h"), "chg_24h": q.get("chg_24h"),
            "price": q.get("price"),
            "fp_edge": edge["edge"], "fp_samples": edge["samples"],
            "fingerprint_bullish": edge["bullish"],
        }
        # Queue ONLY when a volume surge coincides with a bullish fingerprint — the
        # condition the operator asked to treat as important.
        if score >= QUEUE_SCORE_FLOOR and edge["bullish"]:
            if _queue_signal(conn, pair, score, edge, q, bucket):
                queued += 1
                row["queued"] = True
        ranked.append(row)

    onboarded_targets = _maybe_refingerprint(conn, state, onboarded)
    conn.commit()
    conn.close()

    ranked.sort(key=lambda r: -r["score"])
    OUT_PATH.write_text(json.dumps({
        "generated_at": now,
        "scanned": len(quotes),
        "queued": queued,
        "onboarded": onboarded,
        "refingerprinted": onboarded_targets,
        "top": ranked[:40],
    }, separators=(",", ":")), encoding="utf-8")

    state["vol24h"] = new_vol
    STATE_PATH.write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")

    top = ranked[0] if ranked else {}
    _log(f"scanned {len(quotes)} | queued {queued} | onboarded {len(onboarded)} "
         f"| top {top.get('pair')} score={top.get('score')} "
         f"velnorm={top.get('vel_norm')} fp={top.get('fingerprint_bullish')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
