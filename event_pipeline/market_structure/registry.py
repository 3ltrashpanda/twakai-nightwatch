"""
Fingerprint registry — the single canonical vocabulary of identifications.

Every identification in the system (indicator event, level, or cointopography
zone event) is a *fingerprint*. This module is the one shared source of truth
so producers (detectors, scanners) and consumers (dispatch, scoring, UI) agree
on names — eliminating the disjoint-vocabulary bug where a `breakout` signal
could never resolve its own reaction history.

Two families:
  - INDICATOR fingerprints: emitted by level_detector.py (sma/ema/vwap/bb/rsi/
    pivot/regression/volume). Some are dynamic (sma_approach_50, ema_approach_21),
    so we catalog families/prefixes rather than an exhaustive frozen list.
  - ZONE-EVENT fingerprints: emitted by cointopography (key_levels.py). These are
    the canonical constants below; they MUST be shared because they are the bridge
    that lets zone signals accrue reaction history in level_touches/level_fingerprints.
"""
from __future__ import annotations


# ── Zone-event fingerprints (canonical names — the bridge) ──────────────────────
ZONE_BREAKOUT = "zone_breakout"
ZONE_SUPPORT_BOUNCE = "zone_support_bounce"
ZONE_BREAKOUT_RETEST = "zone_breakout_retest"
ZONE_RECLAIM = "zone_reclaim"            # spring / failed-breakdown recovery
ZONE_REJECTION = "zone_rejection"        # resistance rejection (short, informational)

ZONE_EVENT_FINGERPRINTS = frozenset({
    ZONE_BREAKOUT,
    ZONE_SUPPORT_BOUNCE,
    ZONE_BREAKOUT_RETEST,
    ZONE_RECLAIM,
    ZONE_REJECTION,
})

# Map the key-level scanner's raw state labels → canonical zone-event fingerprints.
# key_levels.classify_latest_reaction emits the left-hand keys today.
ZONE_STATE_TO_FINGERPRINT = {
    "support_bounce": ZONE_SUPPORT_BOUNCE,
    "breakout": ZONE_BREAKOUT,
    "breakout_retest": ZONE_BREAKOUT_RETEST,
    "failed_breakdown": ZONE_RECLAIM,
    "resistance_rejection": ZONE_REJECTION,
}

# Long-tradeable zone events for the competition (spot-long only).
ZONE_LONG_FINGERPRINTS = frozenset({
    ZONE_SUPPORT_BOUNCE, ZONE_BREAKOUT, ZONE_BREAKOUT_RETEST, ZONE_RECLAIM,
})


# ── Indicator fingerprint families (catalog; tolerant of dynamic suffixes) ──────
INDICATOR_PREFIXES = (
    "sma_cross_", "sma_approach_", "ema_approach_",
    "vwap_approach_", "bb_", "rsi_", "reg_", "regression_",
    "pivot_high_approach", "pivot_low_approach", "volume_spike",
    "fvg_", "ob_", "fib_", "prior_day_", "prior_week_",
    "equal_highs", "equal_lows", "round_number",
    # momentum + flow families
    "ema_golden_cross", "ema_death_cross", "macd_cross_", "breakout_bar",
    "accel_flip_", "obv_",
    # extended strategy events (2026-06-24)
    "ema_cross_", "ema_bull_stack", "macd_", "volume_", "vwap_",
    "higher_low", "rsi_",
)


# ── confidence_kind: what a `confidence`/score number actually means ────────────
CONF_STATISTICAL_EDGE = "statistical_edge"   # from fingerprint reaction history
CONF_ZONE_CONVICTION = "zone_conviction"     # from cointopography geometry only
CONF_COMPOSITE = "composite"                 # blended FingerprintScore

# ── source: which subsystem produced the record ────────────────────────────────
SOURCE_FINGERPRINT = "fingerprint"
SOURCE_COINTOPOGRAPHY = "cointopography"
SOURCE_TOKEN_WORKER = "token_worker"


def normalize_event_type(raw: str) -> str:
    """Map any producer's raw label to a canonical fingerprint name.

    Zone state labels are translated to their `zone_*` fingerprint; indicator
    names already match the canonical vocabulary and pass through unchanged.
    """
    if not raw:
        return ""
    return ZONE_STATE_TO_FINGERPRINT.get(raw, raw)


def is_zone_event(name: str) -> bool:
    """True if `name` is a canonical zone-event fingerprint (or a raw zone state)."""
    return name in ZONE_EVENT_FINGERPRINTS or name in ZONE_STATE_TO_FINGERPRINT


def is_indicator_event(name: str) -> bool:
    """True if `name` looks like an indicator fingerprint family member."""
    return any(name.startswith(p) or name == p for p in INDICATOR_PREFIXES)
