#!/usr/bin/env python
"""Seed 5m candle history for watchlist tokens that have no Binance feed.

The CMC plan has no historical OHLCV, so we backfill from CoinGecko's market_chart
(5-minutely for the last day on the demo tier). CoinGecko tickers are ambiguous
(BEAT, EDGE map to several coins), so each symbol is DISAMBIGUATED by matching the
CoinGecko spot price against the CMC price within a tolerance — we only seed the coin
that is actually the one the rest of the stack is quoting. The resolved CoinGecko id is
written back to scanner_watchlist.json so the live scanner reuses it, and a scoped
re-fingerprint is triggered so the seeded pairs become tradeable immediately.

Usage:  bin/python scripts/seed_watchlist_history.py [--symbol BEAT --symbol EDGE]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

DB_PATH = REPO_ROOT / "user_data" / "agent" / "market_structure.sqlite"
WATCHLIST_PATH = REPO_ROOT / "user_data" / "signals" / "scanner_watchlist.json"
FEATHER_DIR = REPO_ROOT / "user_data" / "data" / "binanceus"
CG_BASE = "https://api.coingecko.com/api/v3"
PRICE_TOLERANCE = 0.08          # CoinGecko vs CMC price must agree within 8%


def _log(m: str) -> None:
    print(f"seed-watchlist: {m}", flush=True)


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


def _cg_key() -> str:
    k = os.environ.get("COINGECKO_API_KEY", "")
    if k:
        return k
    try:
        for line in (REPO_ROOT / ".env").read_text(encoding="utf-8").splitlines():
            if line.startswith("COINGECKO_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _cg_get(path: str, params: dict, key: str) -> dict | list | None:
    url = f"{CG_BASE}/{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"x-cg-demo-api-key": key} if key else {})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310
            return json.loads(r.read())
    except Exception as exc:  # noqa: BLE001
        _log(f"coingecko {path} failed: {exc}")
        return None


def _cmc_prices(symbols: list[str], key: str) -> dict:
    out: dict = {}
    if not (symbols and key):
        return out
    qs = urllib.parse.urlencode({"symbol": ",".join(symbols), "convert": "USD"})
    req = urllib.request.Request(
        f"https://pro-api.coinmarketcap.com/v1/cryptocurrency/quotes/latest?{qs}",
        headers={"X-CMC_PRO_API_KEY": key, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as r:  # noqa: S310
            data = json.loads(r.read()).get("data", {})
    except Exception as exc:  # noqa: BLE001
        _log(f"CMC price call failed: {exc}")
        return out
    for sym, entry in data.items():
        cand = entry if isinstance(entry, list) else [entry]
        best = max(cand, key=lambda c: (c.get("quote", {}).get("USD", {}).get("volume_24h") or 0))
        px = best.get("quote", {}).get("USD", {}).get("price")
        if px:
            out[sym.upper()] = float(px)
    return out


def _resolve_cg_id(sym: str, cmc_price: float, key: str) -> str | None:
    """Pick the CoinGecko id whose live price matches the CMC price (disambiguation)."""
    search = _cg_get("search", {"query": sym}, key) or {}
    candidates = [c["id"] for c in search.get("coins", [])
                  if str(c.get("symbol", "")).upper() == sym][:6]
    if not candidates:
        return None
    if not cmc_price:
        return candidates[0]
    ids = ",".join(candidates)
    prices = _cg_get("simple/price", {"ids": ids, "vs_currencies": "usd"}, key) or {}
    best, best_diff = None, 1e9
    for cid in candidates:
        p = (prices.get(cid) or {}).get("usd")
        if not p:
            continue
        diff = abs(p - cmc_price) / cmc_price
        if diff < best_diff:
            best, best_diff = cid, diff
    if best is not None and best_diff <= PRICE_TOLERANCE:
        _log(f"{sym} → {best} (price match {best_diff*100:.1f}%)")
        return best
    _log(f"{sym}: no CoinGecko candidate matched CMC price ${cmc_price:.4f} (best off {best_diff*100:.0f}%)")
    return None


def _write_feather(pair: str, rows: list[dict]) -> None:
    """Write a freqtrade-format 5m feather so the fingerprint rebuild (which replays
    feathers, not the sqlite candles table) can map + fingerprint the pair."""
    if not rows:
        return
    try:
        import pandas as pd
    except ImportError:
        return
    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["ts"], unit="s", utc=True)
    df = (df[["date", "open", "high", "low", "close", "volume"]]
          .drop_duplicates(subset="date").sort_values("date").reset_index(drop=True))
    FEATHER_DIR.mkdir(parents=True, exist_ok=True)
    out = FEATHER_DIR / f"{pair.replace('/', '_')}-5m.feather"
    df.to_feather(out)


def _seed_candles(conn, pair: str, cg_id: str, key: str) -> int:
    """Backfill 5m candles from CoinGecko market_chart (days=1 ≈ 5-minutely) into BOTH
    the sqlite candles table (live price/scanner) and a feather (fingerprint rebuild)."""
    chart = _cg_get(f"coins/{cg_id}/market_chart",
                    {"vs_currency": "usd", "days": "1"}, key) or {}
    prices = chart.get("prices") or []          # [[ms, price], ...]
    vols = {int(ms // 1000): v for ms, v in (chart.get("total_volumes") or [])}
    if not prices:
        return 0
    rows: list[dict] = []
    seen: set[int] = set()
    for ms, price in prices:
        ts = int(ms) // 1000
        bucket = ts - (ts % 300)                 # snap to 5m
        if not price or price <= 0 or bucket in seen:
            continue
        seen.add(bucket)
        vol = float(vols.get(ts, 0) or 0)
        conn.execute(
            "INSERT OR IGNORE INTO candles (pair,timeframe,ts,open,high,low,close,volume) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (pair, "5m", bucket, price, price, price, price, vol))
        rows.append({"ts": bucket, "open": price, "high": price,
                     "low": price, "close": price, "volume": vol})
    conn.commit()
    _write_feather(pair, rows)
    return len(rows)


def main() -> int:
    ap = argparse.ArgumentParser(description="Seed watchlist history from CoinGecko")
    ap.add_argument("--symbol", action="append", help="restrict to symbol(s)")
    args = ap.parse_args()

    cg = _cg_key()
    if not cg:
        _log("no COINGECKO_API_KEY — cannot seed")
        return 0

    wl = {}
    try:
        wl = json.loads(WATCHLIST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    symbols = [s.upper() for s in (args.symbol or wl.get("symbols", []))]
    # Only seed symbols with no Binance feed (others already have candles).
    from event_pipeline.market_structure.schema import open_db
    conn = open_db(DB_PATH)
    have_real = {r[0] for r in conn.execute(
        "SELECT DISTINCT pair FROM candles WHERE volume>0").fetchall()}
    targets = [s for s in symbols if f"{s}/USDT" not in have_real]
    if not targets:
        _log("nothing to seed (all watchlist pairs already have a feed)")
        conn.close()
        return 0

    cmc_prices = _cmc_prices(targets, _cmc_key())
    resolved = wl.get("coingecko_ids", {})
    seeded: list[str] = []
    for sym in targets:
        cg_id = resolved.get(sym) or _resolve_cg_id(sym, cmc_prices.get(sym, 0.0), cg)
        if not cg_id:
            continue
        resolved[sym] = cg_id
        n = _seed_candles(conn, f"{sym}/USDT", cg_id, cg)
        _log(f"{sym}/USDT seeded {n} candle(s) from {cg_id}")
        if n:
            seeded.append(f"{sym}/USDT")
        time.sleep(2.5)                          # respect CoinGecko demo rate limit
    conn.close()

    # Persist resolved ids so the live scanner + future seeds reuse them.
    wl["coingecko_ids"] = resolved
    WATCHLIST_PATH.write_text(json.dumps(wl, indent=2), encoding="utf-8")

    # Full rebuild (map replay + fingerprint aggregation) so the seeded pairs get real
    # level_fingerprints, not just zones — that is what makes them tradeable.
    if seeded:
        argv = ["bin/python", "scripts/run_ingest_rebuild.py"]
        for p in seeded:
            argv += ["--pair", p]
        try:
            subprocess.Popen(argv, cwd=str(REPO_ROOT),  # noqa: S603
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _log(f"re-fingerprint spawned for {', '.join(seeded)}")
        except Exception as exc:  # noqa: BLE001
            _log(f"re-fingerprint spawn failed: {exc}")
    _log(f"done — seeded {len(seeded)} pair(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
