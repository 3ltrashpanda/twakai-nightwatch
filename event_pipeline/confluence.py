"""Confluence engine — combine a zone, co-occurring fingerprints, candlestick
structure, higher-timeframe trend and liquidity into ONE conviction, with
data-driven exits and a fluke-guarded continuous-learning multiplier.

This is the engine behind the (previously "PENDING") stacked-setup panels:

  * Confluence stacking          — zone + agreeing signals → single conviction
  * Multi-fingerprint matching   — co-occurring setups scored together
  * HTF confluence               — 1h / 4h trend agreement gates & weights
  * Liquidity-weighted zones      — volume × dwell × HTF-major boosts conviction
  * Candlestick entries           — pattern setups at zones & major swings
  * Data-driven exits             — TP / stop / time-stop from reaction stats
  * Continuous-learning multiplier— realized-outcome weighting, fluke-guarded

The engine is intentionally pure: callers fetch the raw data (zone dict,
fingerprint aggregates, recent touches, indicators, HTF closes, realized
attribution rows) and pass them in. `ConfluenceEngine.evaluate(...)` returns a
`ConfluenceResult` that the router blends into its decision and the dashboard
renders directly.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence


# --------------------------------------------------------------------------- #
# Component weights (only components actually present are normalized over).
# --------------------------------------------------------------------------- #
WEIGHTS = {
    "zone": 0.34,
    "fingerprints": 0.30,
    "liquidity": 0.20,
    "candlestick": 0.16,
}

# Multi-fingerprint matching
FP_MIN_SAMPLES = 60        # below this a fingerprint is too thin to "agree"
FP_FULL_AGREEMENT = 3      # (legacy) kept for reference; stacking now uses FP_STACK_DECAY
FP_STACK_DECAY = 0.5       # #1: each extra agreeing fingerprint adds DECAY^k * quality
PROX_ATR_MULT = 1.5        # #2: a level counts within this many ATR; weight decays to 0 there

# Learning multiplier (Bayesian shrinkage + fluke guard)
LEARN_MIN_SAMPLES = 6      # below this the multiplier stays ~neutral
LEARN_SHRINK_K = 10        # shrink strength: weight = n / (n + K)
LEARN_CAP_LOW = 0.70
LEARN_CAP_HIGH = 1.30

# HTF gating
HTF_BOTH_AGREE = 1.10
HTF_ONE_AGREE = 1.0
HTF_ONE_AGAINST = 0.72
HTF_BOTH_AGAINST = 0.45    # also blocks a long entry

# Stale-data guard: if the newest candle is older than this, the price/exits are
# untrustworthy — zero the conviction and skip rather than trade on a stale feed.
STALE_DATA_MAX_AGE_S = 1800   # 30 min (6× the 5m candle period)

# Exit sanity caps — a thin reaction distribution can otherwise produce absurd
# stops/targets (e.g. a 33%-wide stop). Keep exits within tradeable bounds.
MAX_STOP_PCT = 0.08      # stop never more than 8% from entry
MIN_STOP_PCT = 0.004     # stop never tighter than 0.4% (avoid noise stop-outs)
MAX_STOP_ATR = 4.0       # …and never more than 4×ATR
MAX_TP_PCT = 0.15        # take-profit never more than 15% from entry


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


@dataclass
class ConfluenceComponent:
    name: str
    score: float
    weight: float
    detail: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "score": round(self.score, 4),
                "weight": self.weight, "detail": self.detail}


@dataclass
class ConfluenceResult:
    pair: str
    direction: str                       # long | neutral
    conviction: float                    # final 0-1 (after HTF gate + learning)
    base_conviction: float               # before HTF gate + learning
    components: list[ConfluenceComponent] = field(default_factory=list)
    matched_fingerprints: list[dict] = field(default_factory=list)
    agreement_count: int = 0
    htf: dict = field(default_factory=dict)
    candlestick: dict = field(default_factory=dict)
    liquidity: dict = field(default_factory=dict)
    exits: dict = field(default_factory=dict)
    learning: dict = field(default_factory=dict)
    signature: str = ""
    reason_codes: list[str] = field(default_factory=list)
    stale: bool = False
    data_age_s: int | None = None

    def to_dict(self) -> dict:
        return {
            "pair": self.pair,
            "direction": self.direction,
            "conviction": round(self.conviction, 4),
            "base_conviction": round(self.base_conviction, 4),
            "stale": self.stale,
            "data_age_s": self.data_age_s,
            "components": [c.to_dict() for c in self.components],
            "matched_fingerprints": self.matched_fingerprints,
            "agreement_count": self.agreement_count,
            "htf": self.htf,
            "candlestick": self.candlestick,
            "liquidity": self.liquidity,
            "exits": self.exits,
            "learning": self.learning,
            "signature": self.signature,
            "reason_codes": self.reason_codes,
        }


# --------------------------------------------------------------------------- #
# Candlestick detection — pure, from a list of recent OHLC dicts (oldest→newest)
# --------------------------------------------------------------------------- #
def detect_candlestick(candles: Sequence[dict]) -> dict:
    """Detect a bullish reversal/continuation pattern in the last 1-3 candles.

    `candles` is a list of {open, high, low, close} dicts, oldest first.
    Returns {pattern, score(0-1), bullish(bool)} for the strongest match.
    """
    rows = [c for c in candles if c and c.get("high") is not None][-3:]
    if len(rows) < 2:
        return {"pattern": "none", "score": 0.0, "bullish": False}

    def body(c):       return abs(c["close"] - c["open"])
    def rng(c):        return max(c["high"] - c["low"], 1e-12)
    def upper_wick(c): return c["high"] - max(c["close"], c["open"])
    def lower_wick(c): return min(c["close"], c["open"]) - c["low"]
    def is_bull(c):    return c["close"] >= c["open"]

    last = rows[-1]
    prev = rows[-2]
    best = {"pattern": "none", "score": 0.0, "bullish": False}

    def consider(pattern, score, bullish=True):
        nonlocal best
        if score > best["score"]:
            best = {"pattern": pattern, "score": round(_clamp(score), 4), "bullish": bullish}

    # Hammer — small body, long lower wick, little upper wick
    if rng(last) > 0:
        lw = lower_wick(last) / rng(last)
        uw = upper_wick(last) / rng(last)
        bd = body(last) / rng(last)
        if lw >= 0.5 and uw <= 0.2 and bd <= 0.4:
            consider("hammer", 0.45 + lw * 0.4, True)

    # Bullish engulfing — green candle engulfs prior red body
    if is_bull(last) and not is_bull(prev):
        if last["close"] >= prev["open"] and last["open"] <= prev["close"]:
            cover = body(last) / max(body(prev), 1e-12)
            consider("bullish_engulfing", 0.55 + _clamp((cover - 1) * 0.3), True)

    # Piercing line — green closes above midpoint of prior red body
    if is_bull(last) and not is_bull(prev):
        mid = (prev["open"] + prev["close"]) / 2.0
        if last["open"] < prev["close"] and last["close"] > mid and last["close"] < prev["open"]:
            consider("piercing", 0.5, True)

    # Morning star — red, small-body, strong green (needs 3 candles)
    if len(rows) == 3:
        c1, c2, c3 = rows
        if (not is_bull(c1) and body(c2) / rng(c2) <= 0.35 and is_bull(c3)
                and c3["close"] > (c1["open"] + c1["close"]) / 2.0):
            consider("morning_star", 0.7, True)

    # Bullish marubozu / strong demand candle
    if is_bull(last) and body(last) / rng(last) >= 0.8 and upper_wick(last) / rng(last) <= 0.1:
        consider("demand_marubozu", 0.5, True)

    return best


# --------------------------------------------------------------------------- #
# Multi-fingerprint matching
# --------------------------------------------------------------------------- #
def multi_fingerprint_match(
    fingerprints: Sequence[dict],
    active_levels,
    *,
    direction: str = "long",
) -> tuple[list[dict], float, int]:
    """Find co-occurring fingerprints that AGREE with `direction` at the active
    levels, and score them together.

    Returns (matched, score 0-1, agreement_count).
    A fingerprint agrees if it has an edge, enough samples, its dominant
    direction is bullish (for long), and its level_type is currently active.

    `active_levels` is either a plain set[str] of active level_types (binary,
    proximity weight 1.0) OR a dict[level_type -> proximity_weight in 0..1] that
    GRADES each level by how close current price is to it (1.0 at the level,
    decaying to 0 at PROX_ATR_MULT*ATR away). A fingerprint's contribution is
    scaled by that proximity weight, so a setup scores higher the closer price is
    and starts counting on the *approach* — not only on an exact touch.

    Scoring (#1 — genuine stacking, no mean-dilution): the best agreeing signal
    sets the floor at full weight; each additional agreeing fingerprint ADDS a
    geometrically-decaying bonus (FP_STACK_DECAY^k * quality). Adding a weaker
    co-signal can therefore only RAISE the score, never average it down.
    """
    want_bull = direction == "long"
    is_map = isinstance(active_levels, dict)
    matched: list[dict] = []
    for fp in fingerprints:
        lt = fp.get("level_type")
        samples = int(fp.get("sample_count") or fp.get("samples") or 0)
        edge = float(fp.get("directional_edge") or fp.get("edge") or 0.0)
        dom = str(fp.get("dominant_direction") or "")
        has_edge = bool(fp.get("has_edge"))
        if active_levels and lt not in active_levels:
            continue
        # #2 — graded proximity: weight this fingerprint by how close price is to
        # its level. A set => binary 1.0; a map => the per-level proximity weight.
        prox_w = float(active_levels.get(lt, 1.0)) if is_map else 1.0
        if prox_w <= 0.0:
            continue  # too far from the level to count yet
        if samples < FP_MIN_SAMPLES or not has_edge:
            continue
        agrees = (dom == "bullish" or edge > 0) if want_bull else (dom == "bearish" or edge < 0)
        if not agrees:
            continue
        # Quality: |edge| reliability scaled by sufficiency, then graded by proximity.
        suff = _clamp(samples / 150.0)
        quality = _clamp(abs(edge) * 2.0) * (0.5 + 0.5 * suff) * prox_w
        matched.append({
            "level_type": lt,
            "timeframe": fp.get("timeframe"),
            "edge": round(edge, 4),
            "samples": samples,
            "dominant_direction": dom,
            "proximity": round(prox_w, 3),
            "quality": round(quality, 4),
        })

    if not matched:
        return [], 0.0, 0

    matched.sort(key=lambda m: -m["quality"])
    count = len(matched)
    # #1 — stacking sum: best signal at full weight + diminishing bonus per extra
    # agreeing fingerprint. Monotonic in confluence; a weak co-signal never dilutes.
    stacked = 0.0
    for k, m in enumerate(matched):
        stacked += (FP_STACK_DECAY ** k) * m["quality"]
    score = _clamp(stacked)
    return matched, score, count


# --------------------------------------------------------------------------- #
# HTF confluence — agreement of higher-timeframe trend with the entry direction
# --------------------------------------------------------------------------- #
def _trend_of(closes: Sequence[float]) -> str:
    """Classify trend from a close series via fast/slow EMA + slope."""
    cs = [float(c) for c in closes if c is not None]
    if len(cs) < 20:
        return "neutral"

    def ema(series, n):
        k = 2.0 / (n + 1)
        e = series[0]
        for v in series[1:]:
            e = v * k + e * (1 - k)
        return e

    fast = ema(cs, 20)
    slow = ema(cs, min(50, len(cs)))
    last = cs[-1]
    if last > slow and fast >= slow:
        return "bull"
    if last < slow and fast <= slow:
        return "bear"
    return "neutral"


def multi_tf_trend(closes_by_tf: dict) -> dict:
    """Classify trend on EVERY timeframe so the system never reduces a coin to one
    regime label. A 1m/5m bull can live inside a 1d/1w bear; this surfaces that.
    Returns {tf: 'bull'|'bear'|'neutral'|'unknown'}."""
    return {tf: (_trend_of(cs) if cs else "unknown") for tf, cs in (closes_by_tf or {}).items()}


def htf_confluence(
    closes_1h: Sequence[float] | None,
    closes_4h: Sequence[float] | None,
    *,
    direction: str = "long",
    near_trend: str = "unknown",
) -> dict:
    """Return HTF trend agreement + a conviction gate multiplier.

    `gate` multiplies the base conviction; `block` is True when both HTFs oppose
    a long and the entry should not be taken as a long.
    """
    t1 = _trend_of(closes_1h) if closes_1h else "unknown"
    t4 = _trend_of(closes_4h) if closes_4h else "unknown"
    want = "bull" if direction == "long" else "bear"
    against = "bear" if direction == "long" else "bull"

    votes = [t for t in (t1, t4) if t in ("bull", "bear")]
    agree = sum(1 for t in votes if t == want)
    oppose = sum(1 for t in votes if t == against)

    near_with_us = near_trend == want   # entry-timeframe trend is on our side
    softened = False
    if oppose >= 2:
        # Both higher timeframes oppose. A regime is not one label across all
        # timeframes: a short hold can ride a near-term move that runs against the
        # bigger trend. So if the ENTRY timeframe is with us, don't hard-block —
        # size down and let it through. Only block when the near term opposes too.
        if near_with_us:
            gate, block, softened = HTF_BOTH_AGAINST, False, True
        else:
            gate, block = HTF_BOTH_AGAINST, True
    elif oppose == 1 and agree == 0:
        gate, block = HTF_ONE_AGAINST, False
    elif agree >= 2:
        gate, block = HTF_BOTH_AGREE, False
    elif agree == 1 and oppose == 0:
        gate, block = HTF_ONE_AGREE, False
    else:
        gate, block = 1.0, False

    # A near-term trend with us when the higher frames are neutral gives a small lift.
    if near_with_us and not softened and gate <= 1.0 and agree < 2:
        gate = min(gate * 1.05, HTF_BOTH_AGREE)

    return {
        "tf_1h": t1, "tf_4h": t4, "near": near_trend,
        "agree": agree, "oppose": oppose,
        "gate": round(gate, 3), "block": block,
        "softened_by_near": softened,
    }


# --------------------------------------------------------------------------- #
# Liquidity-weighted zones — volume × dwell × HTF-major significance
# --------------------------------------------------------------------------- #
def liquidity_weight(zone: dict) -> dict:
    """Score how MAJOR a level is — the strongest bounce/reject setups happen at
    levels that are significant across many timeframes AND hold the highest
    relative volume (e.g. the TRX 0.32 level: 5m/1h/4h/1d + highest volume).

    Expects (computed relative to the pair's other zones, 0-1):
      timeframes        list of TFs the level is significant in
      volume_rel        this zone's volume vs the pair's biggest-volume zone
      significance_rel  this zone's significance vs the pair's most significant
      dwell_ratio       fraction of time price lingered at the level
    Falls back to absolute fields when the relative ones aren't supplied.
    """
    if not zone:
        return {"score": 0.0, "volume_rel": 0.0, "dwell": 0.0,
                "tf_score": 0.0, "tf_count": 0, "timeframes": []}

    tfs = zone.get("timeframes") or []
    if isinstance(tfs, str):
        import json as _json
        try:
            tfs = _json.loads(tfs)
        except Exception:
            tfs = []
    n_tf = len(tfs) if isinstance(tfs, (list, tuple)) else 0
    n_tf = max(n_tf, int(zone.get("confluence_count") or 0))
    # Multi-timeframe significance — a level confirmed on 4+ timeframes is MAJOR.
    tf_score = _clamp(n_tf / 4.0)

    # Relative volume held in the zone (vs the pair's biggest-volume zone).
    vol_rel = zone.get("volume_rel")
    if vol_rel is None:  # fallback to a volume-ratio proxy
        vol_rel = _clamp(float(zone.get("avg_volume_ratio") or 0.0) / 2.0)
    vol_rel = _clamp(float(vol_rel))

    # Relative significance (raw significance is an unbounded magnitude, so it
    # must be normalized against the pair's zones, not clamped directly).
    sig_rel = _clamp(float(zone.get("significance_rel") or 0.0))
    dwell = _clamp(float(zone.get("dwell_ratio") or 0.0))

    # Heavily weight the two things that defined the TRX setup: how many
    # timeframes the level matters on, and how much relative volume it holds.
    # Classification bonus: major zones (1d/1w/1mo) get a score lift.
    classification = str(zone.get("classification", "minor")).lower()
    is_major = classification == "major"
    class_bonus = 0.10 if is_major else 0.0

    # Reaction sharpness: reward levels with a history of measured reactions.
    reaction_count = int(zone.get("reaction_count") or 0)
    reaction_rate = float(zone.get("reaction_rate") or 0.0)
    import math as _m
    reaction_bonus = _clamp(0.08 * _m.log1p(reaction_count) * min(reaction_rate, 3.0))

    score = _clamp(0.30 * tf_score + 0.25 * vol_rel + 0.18 * sig_rel + 0.12 * dwell
                   + class_bonus + 0.15 * reaction_bonus)
    return {
        "score": round(score, 4),
        "tf_count": n_tf,
        "timeframes": list(tfs),
        "tf_score": round(tf_score, 4),
        "significance_rel": round(sig_rel, 4),
        "volume_rel": round(vol_rel, 4),
        "dwell": round(dwell, 4),
        "classification": classification,
        "reaction_count": reaction_count,
        "reaction_rate": round(reaction_rate, 3),
    }


# --------------------------------------------------------------------------- #
# Data-driven exits — TP / stop / time-stop from the reaction distribution
# --------------------------------------------------------------------------- #
def data_driven_exits(
    entry: float,
    atr: float,
    zone: dict,
    touches: Sequence[dict],
    matched_fps: Sequence[dict],
    *,
    timeframe: str = "5m",
) -> dict:
    """Derive stop / take-profit / time-stop from how price has historically
    reacted at this kind of level (level_reactions distribution), not fixed
    multiples. Guarantees R:R >= 1.5."""
    if entry <= 0:
        return {}
    atr = max(atr, entry * 0.001)  # floor ATR so degenerate inputs don't explode

    # Favorable / adverse reaction magnitudes from realized touch outcomes (%).
    favorable = []
    adverse = []
    for t in touches:
        d = t.get("close_3_delta_pct")
        if d is None:
            continue
        d = float(d)
        # Prefer the close-based MAX excursion (how far the reaction actually ran
        # on a close basis) over just the bar-3 close; fall back to it when the
        # close-run column isn't populated yet (pre-recompute → defaults 0.0).
        if d > 0:
            run = abs(float(t.get("max_up_close_pct") or 0.0))
            favorable.append(max(run, abs(d)))
        else:
            run = abs(float(t.get("max_down_close_pct") or 0.0))
            adverse.append(max(run, abs(d)))

    def _median(xs):
        if not xs:
            return None
        s = sorted(xs)
        m = len(s) // 2
        return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2.0

    med_fav = _median(favorable)      # percent
    med_adv = _median(adverse)        # percent

    # Stop distance: from adverse reaction stat, floored to ATR, and never above
    # the zone's lower boundary when we have a confirmed zone.
    if med_adv is not None:
        stop_dist = entry * (med_adv / 100.0)
    else:
        stop_dist = atr * 1.5
    # Clamp the stop into tradeable bounds — a thin/outlier reaction distribution
    # must not produce a 33%-wide (or hair-thin) stop.
    stop_dist = max(stop_dist, atr * 1.0, entry * MIN_STOP_PCT)
    stop_dist = min(stop_dist, atr * MAX_STOP_ATR, entry * MAX_STOP_PCT)

    level_lower = float(zone.get("level_lower") or zone.get("lower") or 0.0)
    if level_lower > 0 and level_lower < entry:
        # Honor the zone boundary, but never let it blow past the max-stop cap.
        stop_price = min(entry - stop_dist, level_lower * 0.997)
        stop_price = max(stop_price, entry - entry * MAX_STOP_PCT)
    else:
        stop_price = entry - stop_dist
    stop_dist = entry - stop_price
    if stop_dist <= 0:
        stop_dist = max(atr * 1.5, entry * MIN_STOP_PCT)
        stop_price = entry - stop_dist

    # Take-profit: from favorable reaction stat, enforce R:R >= 1.5, cap the reach.
    if med_fav is not None:
        tp_dist = entry * (med_fav / 100.0)
    else:
        tp_dist = stop_dist * 2.0
    tp_dist = max(tp_dist, stop_dist * 1.5)
    tp_dist = min(tp_dist, entry * MAX_TP_PCT)
    take_profit = entry + tp_dist

    # Time-stop: fingerprint reactions are measured over a 3-candle horizon, so
    # give a setup ~4x that to resolve before abandoning it.
    bars_per = {"5m": 1, "15m": 1, "1h": 1, "4h": 1}.get(timeframe, 1)
    time_stop_bars = 12 * bars_per
    if matched_fps:
        # Stronger agreement → allow a touch more time to work.
        time_stop_bars = int(12 + 4 * _clamp(len(matched_fps) / 3.0)) * bars_per

    rr = tp_dist / stop_dist if stop_dist > 0 else 0.0
    return {
        "entry": round(entry, 8),
        "stop_price": round(stop_price, 8),
        "take_profit_price": round(take_profit, 8),
        "stop_dist_pct": round(100 * stop_dist / entry, 3),
        "tp_dist_pct": round(100 * tp_dist / entry, 3),
        "time_stop_bars": time_stop_bars,
        "expected_r": round(rr, 2),
        "source": "reaction_distribution" if (med_fav or med_adv) else "atr_fallback",
        "samples": len(favorable) + len(adverse),
    }


# --------------------------------------------------------------------------- #
# Continuous-learning multiplier — fluke-guarded realized-outcome weighting
# --------------------------------------------------------------------------- #
def setup_signature(pair: str, strategy: str, level_type: str, regime: str) -> str:
    return "|".join([
        pair or "?", strategy or "?", level_type or "?", regime or "?",
    ])


def learning_multiplier(attribution_rows: Sequence[dict], signature: str) -> dict:
    """Weight conviction by how this *kind* of setup has actually resolved.

    Uses Bayesian shrinkage toward neutral so a couple of lucky/unlucky trades
    (a fluke) barely move the multiplier; it only diverges once a real sample
    accumulates. Matches rows by the coarse signature (pair|strategy|level|regime),
    falling back to looser keys when the exact signature is thin.
    """
    pair, strategy, level_type, regime = (signature.split("|") + ["", "", "", ""])[:4]

    def _match(row, keys):
        for k, v in keys.items():
            if v and str(row.get(k) or "") != v:
                return False
        return True

    # Try progressively looser keys until we have enough samples.
    key_sets = [
        {"pair": pair, "strategy": strategy, "level_type": level_type, "regime": regime},
        {"pair": pair, "strategy": strategy, "level_type": level_type},
        {"pair": pair, "strategy": strategy},
        {"strategy": strategy, "level_type": level_type},
        {"strategy": strategy},
    ]
    rows: list[dict] = []
    used_key = ""
    for ks in key_sets:
        ks = {k: v for k, v in ks.items() if v}
        rows = [r for r in attribution_rows if _match(r, ks)]
        if len(rows) >= LEARN_MIN_SAMPLES:
            used_key = ",".join(f"{k}={v}" for k, v in ks.items())
            break
    if not rows:
        return {"multiplier": 1.0, "samples": 0, "win_rate": None, "avg_r": None, "matched_on": ""}

    n = len(rows)
    wins = sum(1 for r in rows if float(r.get("r_multiple") or 0.0) > 0
               or float(r.get("realized_pnl_usd") or 0.0) > 0)
    win_rate = wins / n
    rs = [float(r.get("r_multiple") or 0.0) for r in rows]
    avg_r = sum(rs) / n if rs else 0.0

    # Edge over breakeven, shrunk by sample size.
    shrink = n / (n + LEARN_SHRINK_K)
    edge = (win_rate - 0.5) * 2.0          # -1..+1
    raw_mult = 1.0 + shrink * edge * 0.3   # ±30% at full confidence
    multiplier = _clamp(raw_mult, LEARN_CAP_LOW, LEARN_CAP_HIGH)

    # Fluke guard: below the minimum sample, stay within a tight band of neutral.
    if n < LEARN_MIN_SAMPLES:
        multiplier = _clamp(multiplier, 0.95, 1.05)

    return {
        "multiplier": round(multiplier, 4),
        "samples": n,
        "win_rate": round(win_rate, 4),
        "avg_r": round(avg_r, 4),
        "matched_on": used_key,
    }


# --------------------------------------------------------------------------- #
# The engine
# --------------------------------------------------------------------------- #
class ConfluenceEngine:
    """Stateless evaluator. Feed it the fetched data, get a ConfluenceResult."""

    def evaluate(
        self,
        *,
        pair: str,
        current_price: float,
        indicators: dict,
        zone: dict | None,
        fingerprints: Sequence[dict],
        touches: Sequence[dict],
        candles: Sequence[dict] | None = None,
        closes_1h: Sequence[float] | None = None,
        closes_4h: Sequence[float] | None = None,
        closes_by_tf: dict | None = None,
        attribution_rows: Sequence[dict] | None = None,
        timeframe: str = "5m",
        direction: str = "long",
        data_age_s: int | None = None,
    ) -> ConfluenceResult:
        indicators = indicators or {}
        zone = zone or {}
        fingerprints = list(fingerprints or [])
        touches = list(touches or [])
        attribution_rows = list(attribution_rows or [])
        reasons: list[str] = []

        # ---- stale-data guard: never trade / score on a stale feed ----
        if (data_age_s is not None and data_age_s > STALE_DATA_MAX_AGE_S) or current_price <= 0:
            why = (f"stale data ({data_age_s}s old)" if (data_age_s is not None and data_age_s > STALE_DATA_MAX_AGE_S)
                   else "no current price")
            return ConfluenceResult(
                pair=pair, direction="neutral", conviction=0.0, base_conviction=0.0,
                signature=setup_signature(pair, _strategy_for(zone), "", str(indicators.get("trend_regime") or "")),
                reason_codes=[f"SKIP: {why} — confluence withheld"],
                stale=True, data_age_s=data_age_s,
            )

        # ---- active levels: proximity-graded map level_type -> weight (0..1) ----
        # #2: instead of a binary "touched recently" set, weight each active level by
        # how close current price is to its level_value (1.0 at the level, decaying to
        # 0 at PROX_ATR_MULT*ATR). This grades "close to a level" and lets a setup count
        # on the APPROACH (a nearby level_value), not only on an exact touch event.
        atr_now = float(indicators.get("atr") or 0.0)
        active: dict[str, float] = {}

        def _prox_weight(level_value: float) -> float:
            if level_value <= 0 or current_price <= 0:
                return 1.0  # no usable level value — fall back to binary "present"
            dist = abs(current_price - level_value)
            if atr_now > 0:
                return _clamp(1.0 - dist / (PROX_ATR_MULT * atr_now))
            # ATR unavailable: 0.5% band, graded linearly inside it
            band = current_price * 0.005
            return _clamp(1.0 - dist / band) if band > 0 else 1.0

        for t in touches[:40]:
            lt = t.get("level_type")
            if not lt:
                continue
            w = _prox_weight(float(t.get("level_value") or 0.0))
            if w > active.get(lt, 0.0):   # keep the closest occurrence per level_type
                active[lt] = w
        if zone.get("state") and zone.get("state") not in ("none", None) and zone.get("level_type"):
            zlt = zone["level_type"]
            zw = _prox_weight(float(zone.get("level_price") or zone.get("level_value") or 0.0))
            if zw > active.get(zlt, 0.0):
                active[zlt] = zw

        # ---- 1. multi-fingerprint matching (stacking sum + proximity grading) ----
        matched, fp_score, agree_count = multi_fingerprint_match(
            fingerprints, active, direction=direction
        )
        if agree_count:
            reasons.append(f"{agree_count} fingerprint(s) agree (score {fp_score:.2f})")

        # ---- 2. zone component ----
        zone_conf = bool(zone.get("confirmed"))
        zone_score = _clamp(float(zone.get("conviction") or 0.0))
        if zone_conf and zone_score > 0:
            reasons.append(f"zone {zone.get('state')} conviction {zone_score:.2f}")

        # ---- 3. liquidity weighting ----
        liq = liquidity_weight(zone)

        # ---- 4. candlestick ----
        candle = detect_candlestick(candles or [])
        if candle.get("score", 0) > 0:
            reasons.append(f"candlestick {candle['pattern']} ({candle['score']:.2f})")

        # ---- assemble weighted base conviction over PRESENT components ----
        components: list[ConfluenceComponent] = []
        if zone_conf:
            components.append(ConfluenceComponent("zone", zone_score, WEIGHTS["zone"],
                                                  zone.get("state", "")))
        if agree_count:
            components.append(ConfluenceComponent("fingerprints", fp_score, WEIGHTS["fingerprints"],
                                                  f"{agree_count} agree"))
        if liq["score"] > 0:
            components.append(ConfluenceComponent("liquidity", liq["score"], WEIGHTS["liquidity"],
                                                  f"{liq.get('tf_count', 0)}tf/vol{liq.get('volume_rel', 0):.2f}"))
        if candle["score"] > 0:
            components.append(ConfluenceComponent("candlestick", candle["score"], WEIGHTS["candlestick"],
                                                  candle["pattern"]))

        if components:
            wsum = sum(c.weight for c in components)
            base = sum(c.score * c.weight for c in components) / wsum if wsum else 0.0
        else:
            base = 0.0

        # ---- 5. HTF gate (timeframe-aware: regime is per-timeframe, not one label) ----
        tf_trends = multi_tf_trend(closes_by_tf) if closes_by_tf else {}
        # Near-term trend = the entry timeframe's trend (the horizon a short hold
        # actually rides). Lets a 1m/5m bull through a 1d/1w bear, sized down.
        near_trend = tf_trends.get(timeframe) or tf_trends.get("5m") or tf_trends.get("1m") or "unknown"
        htf = htf_confluence(closes_1h, closes_4h, direction=direction, near_trend=near_trend)
        htf["tf_trends"] = tf_trends
        gate = htf["gate"]
        if htf["block"]:
            reasons.append(f"HTF blocks long (1h={htf['tf_1h']}, 4h={htf['tf_4h']})")
        elif htf.get("softened_by_near"):
            reasons.append(f"HTF bearish but {timeframe} bull — short hold, sized down")
        elif gate > 1.0:
            reasons.append(f"HTF agrees (1h={htf['tf_1h']}, 4h={htf['tf_4h']})")
        elif gate < 1.0:
            reasons.append(f"HTF caution (1h={htf['tf_1h']}, 4h={htf['tf_4h']})")

        # ---- 6. data-driven exits ----
        atr = float(indicators.get("atr") or 0.0)
        exits = data_driven_exits(current_price, atr, zone, touches, matched, timeframe=timeframe)

        # ---- 7. learning multiplier ----
        strategy = _strategy_for(zone)
        dominant_lt = matched[0]["level_type"] if matched else (zone.get("level_type") or "")
        regime = str(indicators.get("trend_regime") or "")
        signature = setup_signature(pair, strategy, dominant_lt, regime)
        learning = learning_multiplier(attribution_rows, signature)
        if learning["samples"] >= LEARN_MIN_SAMPLES and learning["multiplier"] != 1.0:
            reasons.append(
                f"learning ×{learning['multiplier']:.2f} "
                f"({learning['win_rate']:.0%} over {learning['samples']})"
            )

        # ---- final conviction ----
        conviction = _clamp(base * gate * learning["multiplier"])
        final_direction = "neutral" if htf["block"] else direction
        if htf["block"]:
            conviction = min(conviction, 0.0) if base * gate < 0.2 else conviction
            final_direction = "neutral"

        return ConfluenceResult(
            pair=pair,
            direction=final_direction,
            conviction=conviction,
            base_conviction=base,
            components=components,
            matched_fingerprints=matched,
            agreement_count=agree_count,
            htf=htf,
            candlestick=candle,
            liquidity=liq,
            exits=exits,
            learning=learning,
            signature=signature,
            reason_codes=reasons,
            stale=False,
            data_age_s=data_age_s,
        )


def _strategy_for(zone: dict) -> str:
    state = str((zone or {}).get("state") or "")
    return {
        "support_bounce": "zone_support_bounce",
        "breakout_retest": "zone_breakout_retest",
        "breakout": "breakout",
    }.get(state, "ai_router")
