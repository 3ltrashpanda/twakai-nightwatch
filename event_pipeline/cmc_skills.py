from __future__ import annotations

from datetime import date, datetime, timezone
import json
from pathlib import Path
import re


def _number(value) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "0").replace(",", "").strip()
    match = re.search(r"[-+]?\d+(?:\.\d+)?", text)
    if not match:
        return 0.0
    number = float(match.group())
    suffix = text.upper().replace(match.group(), "").strip()
    if suffix.startswith("T"):
        return number * 1_000_000_000_000
    if suffix.startswith("B"):
        return number * 1_000_000_000
    if suffix.startswith("M"):
        return number * 1_000_000
    return number


def detect_oi_dark_flow_setup(metrics: dict) -> dict:
    oi_change = _number(metrics.get("totalOpenInterest", {}).get("percentage_change_24h"))
    volume_change = _number(
        metrics.get("totalVolume", {}).get("pct_change_prev_24h_vs_prior_24h")
    )
    funding = _number(metrics.get("fundingRate", {}).get("current"))
    liquidation = metrics.get("btc_liquidations", {}).get("total_usd_24h", {})
    long_liquidations = _number(liquidation.get("long"))
    short_liquidations = _number(liquidation.get("short"))

    setup = "balanced"
    score = 0.0
    if oi_change <= -1.0 and volume_change >= 10.0:
        setup = "deleveraging"
        score += 0.35
    if funding < 0:
        setup = f"{setup}_short_squeeze_watch"
        score += min(abs(funding) * 20.0, 0.25)
    if short_liquidations > long_liquidations * 1.25:
        score += 0.20
    risk_score = min(
        1.0,
        max(abs(oi_change) / 10.0, volume_change / 100.0),
    )
    return {
        "skill": "detect_oi_dark_flow_setup",
        "setup": setup,
        "confirmation_score": round(min(score, 0.75), 4),
        "risk_score": round(risk_score, 4),
        "evidence": {
            "open_interest_change_24h_pct": oi_change,
            "volume_change_24h_pct": volume_change,
            "funding_rate": funding,
            "btc_long_liquidations_24h_usd": long_liquidations,
            "btc_short_liquidations_24h_usd": short_liquidations,
        },
        "direct_trade_trigger": False,
    }


def altcoin_breakout_scanner_spot(assets: dict[str, dict], market: dict) -> dict:
    market_rsi = _number(market.get("rsi", {}).get("rsi14"))
    market_histogram = _number(market.get("macd", {}).get("histogram"))
    candidates = []
    for symbol, technical in assets.items():
        averages = technical.get("moving_averages", {})
        pivot = _number(technical.get("pivotPoint"))
        ema7 = _number(averages.get("exponential_moving_average_7_day"))
        ema30 = _number(averages.get("exponential_moving_average_30_day"))
        rsi14 = _number(technical.get("rsi", {}).get("rsi14"))
        histogram = _number(technical.get("macd", {}).get("histogram"))
        breakout = pivot > ema7 > ema30 and histogram > 0 and 50 <= rsi14 <= 75
        reversal_watch = rsi14 <= 30 and pivot <= ema7 and histogram < 0
        score = 0.0
        if breakout:
            score = 0.45 + min((pivot / max(ema7, 1e-9) - 1) * 5, 0.25)
        elif reversal_watch:
            score = 0.20 + min((30 - rsi14) / 100, 0.15)
        candidates.append(
            {
                "pair": f"{symbol}/USDT",
                "state": (
                    "breakout_candidate"
                    if breakout
                    else "oversold_reversal_watch"
                    if reversal_watch
                    else "no_setup"
                ),
                "score": round(score, 4),
                "rsi14": rsi14,
                "pivot": pivot,
                "ema7": ema7,
                "ema30": ema30,
                "macd_histogram": histogram,
            }
        )
    candidates.sort(key=lambda row: row["score"], reverse=True)
    return {
        "skill": "altcoin_breakout_scanner_spot",
        "market_regime": (
            "oversold_risk_off"
            if market_rsi < 30 and market_histogram < 0
            else "constructive"
            if market_rsi >= 50 and market_histogram >= 0
            else "mixed"
        ),
        "candidates": candidates,
        "direct_trade_trigger": False,
    }


def macro_news_aggregator(payload: dict, *, as_of: date | None = None) -> dict:
    as_of = as_of or datetime.now(timezone.utc).date()
    rows = payload.get("upcomingEventNews", {}).get("rows", [])
    events = []
    for row in rows:
        if len(row) < 4:
            continue
        try:
            event_date = datetime.strptime(str(row[3]), "%d %B %Y").date()
        except ValueError:
            continue
        days_until = (event_date - as_of).days
        if days_until < 0:
            continue
        title = str(row[0])
        lowered = title.lower()
        severity = (
            "critical"
            if any(word in lowered for word in ("fed", "fomc", "interest rate"))
            else "high"
            if any(word in lowered for word in ("act", "sec", "mica", "regulation"))
            else "medium"
        )
        events.append(
            {
                "title": title,
                "event_date": event_date.isoformat(),
                "days_until": days_until,
                "severity": severity,
                "url": str(row[2]),
                "summary": str(row[1]),
            }
        )
    events.sort(key=lambda row: (row["days_until"], row["title"]))
    critical_window = any(
        row["severity"] == "critical" and row["days_until"] <= 2
        for row in events
    )
    return {
        "skill": "macro_news_aggregator",
        "as_of": as_of.isoformat(),
        "critical_window": critical_window,
        "risk_score": 0.8 if critical_window else 0.25 if events else 0.0,
        "events": events[:20],
        "direct_trade_trigger": False,
    }


def evaluate_cmc_skills(snapshot_dir: Path) -> dict:
    def load(name: str) -> dict:
        return json.loads((snapshot_dir / name).read_text(encoding="utf-8"))

    return {
        "generated_at": int(datetime.now(timezone.utc).timestamp()),
        "signals": [
            detect_oi_dark_flow_setup(load("derivatives.json")),
            altcoin_breakout_scanner_spot(
                load("altcoin_technical.json"),
                load("marketcap_technical.json"),
            ),
            macro_news_aggregator(load("macro_events.json")),
        ],
    }
