"""
Paparazzi — the fundamentals / news / sentiment quick-flow.

A fast, cached, fault-tolerant lookup the router calls at decision time so Claude
can weigh *current* market context (trending status, momentum, news/volume) on top
of the structural fingerprint/zone signal.

Sources (both interfaces the agent already has):
  - TWAK CLI  — `twak trending` (market-wide movers; one shared call, cached) and
    `twak risk <token>` (security flag). TWAK can also expose this over MCP via
    `twak serve` — wired here through the CLI for a synchronous quick lookup.
  - CoinMarketCap — quotes/latest via CMC_API_KEY (per-symbol 1h/24h change + volume).

Design rules:
  - QUICK: trending cached ~5 min (shared across all pairs); per-symbol CMC cached
    ~5 min. So a dispatch is almost always cache hits.
  - SAFE: short timeouts, never raises — returns the last cached value or neutral so
    a fundamentals hiccup can never block a trade decision.
  - The router's own decision subprocess stays MCP-disabled (fast); this flow does the
    fetching and hands Claude a compact snapshot in the prompt.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]

_TRENDING_TTL = 300   # seconds — trending is market-wide, fetch once per 5 min
_TOKEN_TTL = 300      # per-symbol CMC/risk cache
_TWAK_TIMEOUT = 12
_CMC_TIMEOUT = 6

# key -> (fetched_at, value)
_CACHE: dict[str, tuple[float, object]] = {}

_NEUTRAL = {"sentiment": 0.0, "news_volume": 0.0, "risk": 0.0, "_defined": False}


def _cached(key: str, ttl: float, fn):
    now = time.time()
    hit = _CACHE.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    try:
        val = fn()
    except Exception:
        val = hit[1] if hit else None      # serve stale on failure, never raise
    _CACHE[key] = (now, val)
    return val


def _cmc_key() -> str:
    k = os.environ.get("CMC_API_KEY", "")
    if k:
        return k
    # The dashboard may be launched without .env exported — read it directly.
    try:
        for line in (_ROOT / ".env").read_text(encoding="utf-8").splitlines():
            if line.startswith("CMC_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _twak_trending() -> list:
    out = subprocess.run(
        ["twak", "trending", "--sort", "volume", "--limit", "40", "--json"],
        capture_output=True, text=True, timeout=_TWAK_TIMEOUT, stdin=subprocess.DEVNULL,
    )
    if out.returncode != 0 or not out.stdout.strip():
        return []
    data = json.loads(out.stdout)
    if isinstance(data, list):
        return data
    return data.get("data") or data.get("tokens") or []


def _cmc_fear_greed() -> dict | None:
    key = _cmc_key()
    if not key:
        return None
    req = urllib.request.Request(
        "https://pro-api.coinmarketcap.com/v3/fear-and-greed/latest",
        headers={"X-CMC_PRO_API_KEY": key, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=_CMC_TIMEOUT) as r:  # noqa: S310
        d = json.load(r)
    g = d.get("data") or {}
    return {"value": g.get("value"), "classification": g.get("value_classification")}


def _cmc_quote(symbol: str) -> dict | None:
    key = _cmc_key()
    if not key:
        return None
    req = urllib.request.Request(
        "https://pro-api.coinmarketcap.com/v1/cryptocurrency/quotes/latest"
        f"?symbol={symbol}&convert=USD",
        headers={"X-CMC_PRO_API_KEY": key, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=_CMC_TIMEOUT) as r:  # noqa: S310
        d = json.load(r)
    q = d["data"][symbol]["quote"]["USD"]
    return {
        "price": q.get("price"),
        "change_1h": q.get("percent_change_1h"),
        "change_24h": q.get("percent_change_24h"),
        "volume_24h": q.get("volume_24h"),
    }


def lookup(pair: str) -> dict:
    """Fast fundamentals/news snapshot for a pair. Cached, never raises.

    Returns a dict with `_defined: True` when at least one source answered, else the
    neutral stub. Shape is stable so the router prompt builder can read it directly.
    """
    sym = pair.split("/")[0].upper()
    snap: dict = {"pair": pair, "sources": []}

    # Market-wide trending (one shared, cached call).
    trending = _cached("trending", _TRENDING_TTL, _twak_trending) or []
    if trending:
        snap["sources"].append("twak_trending")
    match = next((t for t in trending if str(t.get("symbol", "")).upper() == sym), None)
    snap["is_trending"] = match is not None
    if match:
        snap["trending_rank"] = trending.index(match) + 1
        snap["trending_change_24h"] = match.get("priceChange24h")

    # Per-symbol CoinMarketCap quote (cached).
    cmc = _cached(f"cmc:{sym}", _TOKEN_TTL, lambda: _cmc_quote(sym))
    if cmc:
        snap["sources"].append("coinmarketcap")
        snap["cmc_change_1h"] = cmc.get("change_1h")
        snap["cmc_change_24h"] = cmc.get("change_24h")
        snap["cmc_volume_24h"] = cmc.get("volume_24h")

    # Market-wide Fear & Greed (shared, cached ~15 min).
    fg = _cached("fear_greed", 900, _cmc_fear_greed)
    if fg and fg.get("value") is not None:
        if "coinmarketcap" not in snap["sources"]:
            snap["sources"].append("coinmarketcap")
        snap["fear_greed"] = fg.get("value")
        snap["fear_greed_label"] = fg.get("classification")

    if not snap["sources"]:
        return dict(_NEUTRAL, pair=pair)

    # Crude momentum read for a single-glance signal (Claude still sees the raw numbers).
    chg = (cmc or {}).get("change_24h")
    if chg is None:
        chg = snap.get("trending_change_24h") or 0.0
    snap["sentiment"] = "bullish" if chg > 3 else "bearish" if chg < -3 else "neutral"
    snap["news_volume"] = 1.0 if snap["is_trending"] else 0.3
    snap["_defined"] = True
    return snap


def is_defined() -> bool:
    """Paparazzi is implemented (TWAK trending + CMC). Per-call success still varies."""
    return True
