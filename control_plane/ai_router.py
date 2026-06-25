"""AI routing agent — uses Claude CLI (OAuth session) to produce RouterDecision.

Call `route(state)` with a market state dict and get a RouterDecision back.
Falls back to a conservative rule-based decision if Claude is unavailable.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from pathlib import Path

# Absolute path to claude binary — avoids PATH resolution issues when the process
# is started by a service manager with a restricted environment.
_CLAUDE_BIN = str(Path(os.environ.get("HOME", "/home/trashpanda")) / ".local/bin/claude")

from event_pipeline.models import RouterDecision

_SYSTEM = """\
You are TwakAI, an autonomous BSC spot-long trading agent in a competition.
Your task: analyze a live market state and decide whether to open a paper trade.

Competition constraints:
- Spot long only (no shorts, no leverage)
- Must make at least 1 trade per day to qualify
- Only competition-eligible pairs
- Stop below zone lower boundary
- Minimum reward:risk = 1.5

Respond with ONLY a valid JSON object — no markdown fences, no explanation outside the JSON.
"""

_DECISION_SHAPE = """\
{
  "allowed_to_trade": bool,
  "route_action": "enter" | "hold" | "no_trade",
  "direction": "long" | "neutral",
  "selected_strategy": "zone_support_bounce" | "zone_breakout_retest" | "breakout" | "ai_router",
  "confidence": float (0.0-1.0),
  "stop_price": float | null,
  "take_profit_price": float | null,
  "expected_r": float,
  "reasoning": string (one sentence)
}
"""


def _build_prompt(state: dict) -> str:
    pair = state.get("pair", "?")
    price = state.get("current_price")
    zone = state.get("zone_confirmation", {})
    indicators = state.get("indicators", {})
    fingerprints = state.get("fingerprints", {})
    portfolio = state.get("portfolio", {})

    zone_block = ""
    if zone.get("confirmed"):
        zone_block = f"""
ZONE CONFIRMATION:
  state: {zone.get('state')}
  direction: {zone.get('direction')}
  conviction: {zone.get('conviction')}
  level_price: {zone.get('level_price')}
  level_lower: {zone.get('level_lower')}
  level_upper: {zone.get('level_upper')}
  timeframes: {zone.get('timeframes')}
  reactions: {zone.get('reactions')}
  significance: {zone.get('significance')}
"""
    else:
        zone_block = f"\nZONE CONFIRMATION: none — state={zone.get('state', 'none')}\n"

    fp_block = ""
    if fingerprints:
        fp = fingerprints
        fp_block = f"""
FINGERPRINT SIGNAL:
  level_type: {fp.get('level_type')}
  direction: {fp.get('direction')}
  edge: {fp.get('edge')} (signed deviation from 0.5; positive=bullish)
  signal_confidence: {fp.get('signal_confidence')}
  samples: {fp.get('samples')} historical reactions
  bullish_rate: {fp.get('bullish_rate')}
  bearish_rate: {fp.get('bearish_rate')}
  avg_atr_intensity: {fp.get('avg_atr_intensity')}
  avg_volume_ratio: {fp.get('avg_volume_ratio')}
  reason_codes: {fp.get('reason_codes')}
  regime_used: {fp.get('regime_used')} (level_touches regime for this fingerprint slice)
FINGERPRINT SCORE (composite 0-1; higher = more reliable edge):
  composite: {fp.get('composite')} (headline; sufficiency-scaled quality blend)
  sufficiency: {fp.get('sufficiency')} (sample_count / 15 min, capped at 1)
  consistency: {fp.get('consistency')} (directional reliability, |edge|*2)
  sensitivity: {fp.get('sensitivity')} (1 - choppy_rate; how often touch is decisive)
  intensity: {fp.get('intensity')} (reaction magnitude vs ATR, avg_atr_intensity/2)
  recency: {fp.get('recency')} (recency-weighted edge freshness)
"""

    # Confluence: a single stacked conviction blending zone + co-occurring
    # fingerprints + candlestick + HTF trend + liquidity, plus data-driven exits
    # and a realized-outcome learning multiplier. This is structural context the
    # AI weighs alongside the live price action.
    confl = state.get("confluence") or {}
    confl_block = ""
    if confl:
        htf = confl.get("htf", {})
        ex = confl.get("exits", {})
        learn = confl.get("learning", {})
        candle = confl.get("candlestick", {})
        liq = confl.get("liquidity") or {}
        comps = ", ".join(f"{c['name']}={c['score']}" for c in confl.get("components", []))
        tfs = liq.get("timeframes") or []
        confl_block = f"""
CONFLUENCE (stacked conviction — structural context, weigh against price action):
  conviction: {confl.get('conviction')} (base {confl.get('base_conviction')}, direction {confl.get('direction')})
  components: {comps or 'none'}
  agreeing_fingerprints: {confl.get('agreement_count')} co-occurring
  htf_trend: 1h={htf.get('tf_1h')} 4h={htf.get('tf_4h')} gate=x{htf.get('gate')}{' BLOCK_LONG' if htf.get('block') else ''}
  per_timeframe_trend: {htf.get('tf_trends')}{' (near-term bull inside a higher bear — a SHORT hold can ride it, sized down)' if htf.get('softened_by_near') else ''}
  candlestick: {candle.get('pattern')} ({candle.get('score')})
  level_significance: significant on {liq.get('tf_count', 0)} timeframes {tfs}; relative_volume_in_zone={liq.get('volume_rel')} (1.0 = highest-volume zone for this pair); liquidity_score={liq.get('score')}
  zone_classification: {liq.get('classification', 'unknown')} (major=daily/weekly/monthly institutional level; minor=1h/4h intraday level)
  zone_reactions: {liq.get('reaction_count', 0)} measured reactions; avg_atr_intensity={liq.get('reaction_rate', 0)}
    → Major zones (1d/1w/1mo) carry far more weight — institutional money acts here. Minor zones need additional confluence (fingerprint + candlestick) to enter.
    → A sharp drop INTO a level that is significant on many timeframes AND holds high relative volume is a high-conviction bounce-long; size up when a reversal candle (engulfing/hammer) confirms, keep the stop just below the zone lower boundary.
  data_driven_exits: stop={ex.get('stop_price')} tp={ex.get('take_profit_price')} R={ex.get('expected_r')} time_stop={ex.get('time_stop_bars')}bars (from {ex.get('source')})
  learning_multiplier: x{learn.get('multiplier')} ({learn.get('samples')} realized samples)
"""

    # Portfolio capacity is enforced per-stack in the dispatcher BEFORE the AI call.
    # We do NOT pass position counts to the AI — it must evaluate market conditions only.
    portfolio_block = ""

    # Cautions: borderline indicator readings the dispatcher chose NOT to hard-block.
    # They are advisory — weigh them against the live price action, do not treat as vetoes.
    cautions = state.get("caution_flags") or []
    caution_block = (
        f"\nCAUTIONS (advisory — weigh, do not auto-reject): {', '.join(cautions)}\n"
        if cautions else ""
    )

    # Fundamentals / news quick-flow (TWAK trending + CoinMarketCap). Current market
    # context to weigh alongside the structural signal.
    papa = state.get("paparazzi") or {}
    papa_block = ""
    if papa.get("_defined"):
        rank = f" (rank {papa.get('trending_rank')})" if papa.get("trending_rank") else ""
        chg24 = papa.get("cmc_change_24h", papa.get("trending_change_24h"))
        fg = ""
        if papa.get("fear_greed") is not None:
            fg = f"\n  market_fear_greed: {papa.get('fear_greed')} ({papa.get('fear_greed_label')})"
        papa_block = f"""
FUNDAMENTALS / NEWS (current market context):
  trending_now: {papa.get('is_trending')}{rank}
  sentiment: {papa.get('sentiment')}
  change_1h: {papa.get('cmc_change_1h')}%   change_24h: {chg24}%
  volume_24h_usd: {papa.get('cmc_volume_24h')}{fg}
  sources: {', '.join(papa.get('sources', []))}
"""

    # x402 paid market intelligence (sentiment, narrative) — most valuable signal
    # when present because it reflects live on-chain and social data, not just technicals.
    x402 = state.get("x402_intel") or {}
    x402_block = ""
    if x402 and not x402.get("skip"):
        senti = str(x402.get("sentiment", "neutral")).lower()
        narrative = str(x402.get("narrative", "")).strip()
        x402_block = f"""
X402 PAID MARKET INTEL (verified on-chain payment, high-trust):
  sentiment: {senti}  score: {x402.get('score')}  source: {x402.get('source')}
  narrative: {narrative or 'none'}
  → Weight this heavily: it is derived from real-money intelligence data and has been
    paid for specifically for this routing decision. Bullish intel at a support level
    is a strong confirmation; bearish intel is a serious caution against entering a long.
"""

    return f"""\
Evaluate this market state and return a JSON trading decision.

PAIR: {pair}
CURRENT PRICE: {price}
TIMESTAMP: {state.get('timestamp')}
{zone_block}
INDICATORS:
  rsi: {indicators.get('rsi')}
  ema_12: {indicators.get('ema_12')}
  ema_21: {indicators.get('ema_21')}
  ema_50: {indicators.get('ema_50')}
  ema_200: {indicators.get('ema_200')}
  rolling_vwap: {indicators.get('rolling_vwap')}
  rel_volume: {indicators.get('rel_volume')}
  adx: {indicators.get('adx')}
  atr: {indicators.get('atr')}
  trend_regime: {indicators.get('trend_regime')}
  cycle_phase: {indicators.get('cycle_phase')}
  market_structure_context: {indicators.get('market_structure_context')}
{fp_block}{confl_block}{papa_block}{x402_block}{portfolio_block}{caution_block}
Respond with this exact JSON shape:
{_DECISION_SHAPE}

Key rules:
- YOU are the decision-maker. Read the CURRENT price action — recent candle structure,
  momentum, RSI/EMA/VWAP positioning, volume, trend — and make a sound trading judgment.
  You do NOT need every indicator to align. If the live price action presents a clean long
  setup with favorable risk/reward, you MAY take it even when the fingerprint edge is weak,
  the composite is modest, or some indicators are mixed. Use judgment, not a checklist.
- Prefer R:R >= 1.5 and always set a sensible stop and take-profit.
- For zone entries: stop below level_lower * 0.998; take profit ~2-3x stop distance.
- For entries without a confirmed zone: stop ~1.5x ATR below entry; take profit ~3x ATR above.
- Fingerprint/regime stats (edge, samples, composite) are CONTEXT to weigh, not hard gates:
  a strong composite/edge raises conviction; a weak one warrants caution and smaller conviction
  but does NOT by itself forbid a clearly good price-action setup.
- Return no_trade only when the setup is genuinely poor: bearish/breakdown structure, no
  favorable R:R, or directionless chop with no readable edge in the price action.
- Spot long only. Capacity/limits are enforced downstream — judge market conditions only.
"""


def route(
    state: dict,
    *,
    stack_id: str = "ai-router",
    feature_snapshot_id: str = "",
    model: str = "haiku",
    timeout: int = 90,   # generous so night-watch CPU contention never trips a timeout; full-prompt calls run ~15-25s; headroom so spikes don't fall back to RULE
) -> RouterDecision:
    """Call Claude to evaluate a market state and return a RouterDecision."""
    pair = state.get("pair", "unknown")
    timeframe = state.get("timeframe", "5m")
    decision_id = str(uuid.uuid4())[:16]

    prompt = _build_prompt(state)
    raw_result: str | None = None
    try:
        _env = {**os.environ, "HOME": os.environ.get("HOME", "/home/trashpanda")}
        proc = subprocess.run(
            [_CLAUDE_BIN, "-p", prompt, "--output-format", "json",
             "--no-session-persistence", "--model", model,
             # Router needs text inference only — load NO MCP servers. Without this the CLI
             # tries to init the user's MCP servers (Gmail/Calendar/…) on every call, which
             # hangs variably (often past the timeout) → the whole router falls back to RULE.
             "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_env,
            stdin=subprocess.DEVNULL,   # claude blocks waiting for stdin otherwise → timeout → RULE fallback
        )
        if proc.returncode == 0 and proc.stdout.strip():
            outer = json.loads(proc.stdout.strip())
            raw_result = outer.get("result", "")
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, json.JSONDecodeError,
            OSError):
        pass

    def _to_decision(raw_text: "str | None", eng: str) -> "RouterDecision | None":
        """Parse a model's JSON response into a RouterDecision; None if empty or
        unparseable (so the caller can fall through to the next engine)."""
        if not raw_text:
            return None
        try:
            text = raw_text.strip()
            if text.startswith("```"):
                text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            # tolerate prose around the JSON object
            if not text.startswith("{") and "{" in text and "}" in text:
                text = text[text.find("{"): text.rfind("}") + 1]
            parsed = json.loads(text)
            allowed = bool(parsed.get("allowed_to_trade", False))
            action = str(parsed.get("route_action", "no_trade"))
            direction = str(parsed.get("direction", "neutral"))
            confidence = float(parsed.get("confidence") or 0.0)
            stop = parsed.get("stop_price")
            tp = parsed.get("take_profit_price")
            expected_r = float(parsed.get("expected_r") or 0.0)
            reasoning = str(parsed.get("reasoning", ""))
            strategy = str(parsed.get("selected_strategy", "ai_router"))
        except (KeyError, ValueError, json.JSONDecodeError):
            return None
        entry_price = state.get("current_price")
        return RouterDecision(
            decision_id=decision_id, stack_id=stack_id, pair=pair, timeframe=timeframe,
            allowed_to_trade=allowed, route_action=action, direction=direction,
            final_score=confidence, feature_snapshot_id=feature_snapshot_id,
            selected_strategy=strategy,
            reason_codes=([f"engine:{eng}"] + ([reasoning] if reasoning else [])),
            best_entry=float(entry_price) if entry_price else None,
            stop_price=float(stop) if stop else None,
            take_profit_price=float(tp) if tp else None,
            expected_r_multiple=expected_r, generated_at=int(time.time()),
        )

    # Claude first; if its output is empty OR unparseable (Anthropic outage often
    # returns a non-JSON error blob), fall through to the Gemini brain before
    # dropping to rules. This is the cross-provider redundancy.
    decision = _to_decision(raw_result, "claude")
    if decision is None:
        decision = _to_decision(_gemini_call(prompt), "gemini")
    if decision is not None:
        return decision

    # Fallback: conservative rule-based decision
    return _rule_based_fallback(
        state, decision_id=decision_id, stack_id=stack_id,
        feature_snapshot_id=feature_snapshot_id,
    )


# Named structural-pattern fallback rules. These cover the liquidity/structure
# events that have no statistical fingerprint yet (prior-day/week levels, equal
# highs/lows, round numbers, order blocks), so the agent still has a defined rule
# for them in degraded mode (Claude unavailable) instead of always abstaining.
# Spot-long only — every rule produces a LONG or declines.
_STRUCTURAL_BREAK = {"prior_day_high", "prior_week_high", "equal_highs"}      # momentum breakout
_STRUCTURAL_BOUNCE = {"prior_day_low", "prior_week_low", "equal_lows"}        # support reclaim/bounce
_STRUCTURAL_MAGNET = {"round_number", "ob_bullish"}                           # demand magnet / order block


def _structural_rule(event_type: str, indicators: dict) -> tuple[bool, float, str, str]:
    """Return (allowed, score, strategy, reason) for a named structural setup.

    Uses price-action proxies (trend, RSI, relative volume, VWAP/EMA position)
    since the precise level value isn't in the fallback state. Conservative by
    design — only fires on clean, confirmed long setups.
    """
    rsi = float(indicators.get("rsi") or 50.0)
    rel_volume = float(indicators.get("rel_volume") or 0.0)
    trend = str(indicators.get("trend_regime") or "neutral")
    price = float(indicators.get("_price") or 0.0)
    vwap = float(indicators.get("rolling_vwap") or 0.0)
    e21 = float(indicators.get("ema_21") or 0.0)
    e50 = float(indicators.get("ema_50") or 0.0)
    above_vwap = price > 0 and vwap > 0 and price >= vwap
    above_e21 = price > 0 and e21 > 0 and price >= e21
    not_bearish = trend != "bear"

    if event_type in _STRUCTURAL_BREAK:
        # Breakout of a prior high / equal highs: momentum long on volume.
        confirms = sum([not_bearish, rel_volume >= 1.2, 45 <= rsi <= 70, above_vwap])
        if not_bearish and rel_volume >= 1.1 and 45 <= rsi <= 72 and above_vwap:
            return True, 0.45 + 0.05 * confirms, "breakout", f"structural_break:{event_type}"
    elif event_type in _STRUCTURAL_BOUNCE:
        # Reclaim/bounce off a prior low / equal lows: support long, room to run.
        confirms = sum([not_bearish, rsi_ok := (35 <= rsi <= 58), rel_volume >= 0.9, above_e21])
        if not_bearish and 35 <= rsi <= 60 and rel_volume >= 0.9:
            return True, 0.45 + 0.05 * confirms, "zone_support_bounce", f"structural_bounce:{event_type}"
    elif event_type in _STRUCTURAL_MAGNET:
        # Round-number / bullish order-block demand: long while structure holds.
        confirms = sum([not_bearish, above_e21, 40 <= rsi <= 66, rel_volume >= 1.0])
        if not_bearish and above_e21 and 40 <= rsi <= 66:
            return True, 0.45 + 0.05 * confirms, "ai_router", f"structural_magnet:{event_type}"
    return False, 0.0, "ai_router", f"structural_no_setup:{event_type}"


def _rule_based_fallback(
    state: dict,
    *,
    decision_id: str,
    stack_id: str,
    feature_snapshot_id: str,
) -> RouterDecision:
    """Conservative fallback when Claude is unavailable."""
    pair = state.get("pair", "unknown")
    timeframe = state.get("timeframe", "5m")
    zone = state.get("zone_confirmation", {})
    indicators = state.get("indicators", {})
    fingerprints = state.get("fingerprints", {})
    current_price = float(state.get("current_price") or 0.0)

    confirmed = bool(zone.get("confirmed", False))
    direction = str(zone.get("direction", ""))
    state_label = str(zone.get("state", "none"))
    conviction = float(zone.get("conviction") or 0.0)
    rsi = float(indicators.get("rsi") or 0.0)
    rel_volume = float(indicators.get("rel_volume") or 0.0)
    level_lower = float(zone.get("level_lower") or 0.0)
    atr = float(indicators.get("atr") or 0.0)

    # Zone-based entry
    zone_allowed = (
        confirmed
        and direction == "long"
        and state_label in {"support_bounce", "breakout_retest", "breakout"}
        and conviction >= 0.35
        and 35 <= rsi <= 68
        and rel_volume >= 0.9
        and current_price > 0
        and level_lower > 0
    )

    # Fingerprint-only entry (when no zone confirmation)
    fp_edge = float(fingerprints.get("edge") or 0.0)
    fp_dir = str(fingerprints.get("direction", ""))
    fp_samples = int(fingerprints.get("samples") or 0)
    fp_conf = float(fingerprints.get("signal_confidence") or 0.0)
    fp_composite = float(fingerprints.get("composite") or 0.0)
    fp_allowed = (
        not zone_allowed
        and fp_dir == "bullish"
        and fp_edge >= 0.10
        and fp_samples >= 100
        and fp_conf >= 0.45
        and fp_composite >= 0.15          # composite gate consistent with dispatcher
        and 35 <= rsi <= 65
        and rel_volume >= 1.0
        and current_price > 0
        and atr > 0
    )

    # Confluence-based path + veto. When the confluence engine has stacked a
    # strong, HTF-aligned conviction we can take the trade even without a fully
    # confirmed zone; when HTF strongly opposes a long, confluence vetoes it.
    confl = state.get("confluence") or {}
    confl_conviction = float(confl.get("conviction") or 0.0)
    confl_dir = str(confl.get("direction") or "")
    confl_htf_block = bool((confl.get("htf") or {}).get("block"))
    confl_stale = bool(confl.get("stale"))
    confl_exits = confl.get("exits") or {}
    confl_allowed = (
        bool(confl)
        and confl_dir == "long"
        and not confl_htf_block
        and confl_conviction >= 0.45
        and current_price > 0
    )

    # Named structural-pattern rule for events with no statistical fingerprint
    # (prior-day/week levels, equal H/L, round numbers, order blocks).
    event_type = str(state.get("event_type") or fingerprints.get("level_type") or "")
    struct_allowed, struct_score, struct_strategy, struct_reason = _structural_rule(
        event_type, {**indicators, "_price": current_price}
    )
    struct_allowed = (
        struct_allowed
        and not (zone_allowed or fp_allowed or confl_allowed)
        and not confl_htf_block
        and current_price > 0
        and atr > 0
    )

    # HIGH-CONVICTION DATA PATH. When the AI is down, a setup the STRUCTURE has
    # already validated (strong zone or stacked confluence conviction, or a proven
    # statistical edge) is enough to enter on the data alone. The candle body /
    # volume / divergence gates already filtered the signal upstream, so we do not
    # let rigid rsi/volume bands veto a setup the structure says is strong. This is
    # what lets a 100% support bounce trade instead of being declined.
    best_conv = max(conviction, confl_conviction)
    proven_boost = float(confl.get("proven_edge_boost") or 0.0)
    high_conviction_allowed = (
        current_price > 0
        and (direction == "long" or confl_dir == "long")
        and rsi <= 78                                 # only block extreme overbought
        and (best_conv >= 0.60 or proven_boost >= 0.06)
    )

    # Stale live data → do not trade at all (price/structure untrustworthy).
    allowed = (
        (zone_allowed or fp_allowed or confl_allowed or struct_allowed
         or high_conviction_allowed)
        and not confl_htf_block and not confl_stale
    )
    strategy_name = "zone_support_bounce"
    stop_price = None
    take_profit = None
    expected_r = 0.0
    score = 0.0

    if zone_allowed:
        stop_price = level_lower * 0.997
        strategy_name = "zone_support_bounce" if state_label == "support_bounce" else "zone_breakout_retest"
        # Blend zone conviction with fingerprint composite when available; composite
        # caps at 1 so the blend is always well-scaled.
        score = (conviction + fp_composite) / 2.0 if fp_composite > 0.0 else conviction
    elif fp_allowed:
        stop_price = current_price - atr * 1.5
        strategy_name = "ai_router"
        # Blend signal confidence with composite for a more reliable fallback score.
        score = (fp_conf + fp_composite) / 2.0 if fp_composite > 0.0 else fp_conf
    elif confl_allowed:
        strategy_name = "ai_router"
        score = confl_conviction
    elif struct_allowed:
        stop_price = current_price - atr * 1.5
        strategy_name = struct_strategy
        score = struct_score
    elif high_conviction_allowed:
        strategy_name = "zone_support_bounce" if state_label == "support_bounce" else "ai_router"
        score = best_conv if best_conv > 0 else 0.55
        if level_lower > 0:
            stop_price = level_lower * 0.997
        elif atr > 0:
            stop_price = current_price - atr * 1.5

    # Prefer the confluence engine's data-driven exits whenever they are present
    # and sane — they come from the actual reaction distribution, not a fixed mult.
    if allowed and confl_exits.get("stop_price") and confl_exits.get("take_profit_price"):
        cs = float(confl_exits["stop_price"])
        ct = float(confl_exits["take_profit_price"])
        if 0 < cs < current_price < ct:
            stop_price = cs
            take_profit = ct
            expected_r = float(confl_exits.get("expected_r") or 0.0)

    if allowed and stop_price and take_profit is None and current_price > stop_price:
        stop_dist = current_price - stop_price
        take_profit = current_price + stop_dist * 2.0
        expected_r = 2.0

    # Reason code reflects which path fired, and the confluence conviction.
    if not allowed:
        if confl_stale:
            reason = "rule_fallback:stale_data (Claude unavailable)"
        elif confl_htf_block:
            reason = "rule_fallback:htf_block (Claude unavailable)"
        else:
            reason = "rule_fallback:no_signal (Claude unavailable)"
    elif struct_allowed and not (zone_allowed or fp_allowed or confl_allowed):
        reason = f"rule_fallback:{struct_reason} score={struct_score:.2f} (Claude unavailable)"
    elif confl_allowed and not (zone_allowed or fp_allowed):
        reason = f"rule_fallback:confluence={confl_conviction:.2f} (Claude unavailable)"
    elif high_conviction_allowed and not (zone_allowed or fp_allowed or confl_allowed or struct_allowed):
        reason = f"rule_fallback:high_conviction={best_conv:.2f} edge_boost={proven_boost:.2f} (Claude unavailable)"
    else:
        reason = f"rule_fallback:{state_label} conv={confl_conviction:.2f} (Claude unavailable)"

    return RouterDecision(
        decision_id=decision_id,
        stack_id=stack_id,
        pair=pair,
        timeframe=timeframe,
        allowed_to_trade=allowed,
        route_action="enter" if allowed else "no_trade",
        direction="long" if allowed else "neutral",
        final_score=score if allowed else 0.0,
        feature_snapshot_id=feature_snapshot_id,
        selected_strategy=strategy_name,
        reason_codes=[reason],
        best_entry=current_price if allowed else None,
        stop_price=stop_price,
        take_profit_price=take_profit,
        expected_r_multiple=expected_r,
        generated_at=int(time.time()),
    )


def build_state_from_feather(
    pair: str,
    data_dir: Path,
    key_levels_path: Path,
    *,
    timeframe: str = "5m",
    fingerprint_data: dict | None = None,
    portfolio: dict | None = None,
) -> dict:
    """Build a routing state dict from feather OHLCV data + key_levels.json."""
    import pandas as pd
    from event_pipeline.key_levels import normalize_ohlcv

    symbol = pair.replace("/", "_")
    feather_path = data_dir / f"{symbol}-{timeframe}.feather"
    state: dict = {
        "pair": pair,
        "timeframe": timeframe,
        "timestamp": int(time.time()),
        "current_price": None,
        "indicators": {},
        "zone_confirmation": {"state": "none", "confirmed": False, "conviction": 0.0},
        "fingerprints": fingerprint_data or {},
        "portfolio": portfolio or {},
    }

    if not feather_path.exists():
        return state

    try:
        df = pd.read_feather(feather_path)
        df = normalize_ohlcv(df.tail(400).reset_index(drop=True))
        if df.empty:
            return state
        last = df.iloc[-1]
        state["current_price"] = float(last["close"])
        state["timestamp"] = int(pd.Timestamp(last["date"]).timestamp())

        # Basic indicators from the OHLCV without talib
        closes = df["close"].astype(float)
        volumes = df["volume"].astype(float)
        highs = df["high"].astype(float)
        lows = df["low"].astype(float)

        # EMA helper
        def ema(series: "pd.Series", n: int) -> float:
            result = series.ewm(span=n, adjust=False).mean()
            return round(float(result.iloc[-1]), 8)

        def rsi_val(series: "pd.Series", n: int = 14) -> float:
            delta = series.diff()
            gain = delta.clip(lower=0).rolling(n).mean()
            loss = (-delta.clip(upper=0)).rolling(n).mean()
            rs = gain / loss.replace(0, float("nan"))
            r = 100 - 100 / (1 + rs)
            return round(float(r.iloc[-1]), 2)

        def atr_val(h: "pd.Series", l: "pd.Series", c: "pd.Series", n: int = 14) -> float:
            tr = (h - l).clip(lower=0)
            return round(float(tr.rolling(n).mean().iloc[-1]), 8)

        vol_sma = volumes.rolling(20).mean()
        rel_vol = float(volumes.iloc[-1] / vol_sma.iloc[-1]) if vol_sma.iloc[-1] > 0 else 1.0
        tp = (closes + highs + lows) / 3.0
        pv = (tp * volumes).rolling(288, min_periods=30).sum()
        rv = volumes.rolling(288, min_periods=30).sum()
        vwap = float((pv / rv.replace(0, float("nan"))).iloc[-1])

        e12, e21, e50, e200 = ema(closes, 12), ema(closes, 21), ema(closes, 50), ema(closes, 200)
        r = rsi_val(closes)
        atr = atr_val(highs, lows, closes)

        bull_trend = closes.iloc[-1] > e200 and e50 > e200
        bear_trend = closes.iloc[-1] < e200
        trend_regime = "bull" if bull_trend else ("bear" if bear_trend else "neutral")

        state["indicators"] = {
            "ema_12": e12, "ema_21": e21, "ema_50": e50, "ema_200": e200,
            "rsi": r, "adx": None, "atr": atr,
            "rolling_vwap": round(vwap, 8),
            "rel_volume": round(rel_vol, 4),
            "trend_regime": trend_regime,
            "cycle_phase": "discount" if r < 38 else ("markup" if r > 62 else "balance"),
            "market_structure_context": "channel_mid",
        }
    except Exception:
        pass

    # Load zone confirmation from key_levels.json
    try:
        payload = json.loads(key_levels_path.read_text(encoding="utf-8"))
        pair_books = payload.get("pairs", [])
        book = next((b for b in pair_books if b.get("pair") == pair), None)
        if book:
            confirmation = book.get("confirmation", {})
            state["zone_confirmation"] = confirmation
    except (OSError, json.JSONDecodeError):
        pass

    return state


# ---------------------------------------------------------------------------
# #2 — Claude management agent. Decides how to manage an OPEN position
# (hold / take_partial / tighten_trail / add / exit), overriding the rule-based
# plan when it has a clear read. Falls back to "hold" when Claude is unavailable
# (so the conviction-derived rule management keeps running).
# ---------------------------------------------------------------------------
_MANAGE_SHAPE = (
    '{"action":"hold"|"take_partial"|"tighten_trail"|"add"|"exit",'
    '"fraction":float,"new_stop":float|null,"reasoning":string}'
)


def _claude_call(prompt: str, *, model: str = "haiku", timeout: int = 45) -> "str | None":
    """Shared headless Claude call (text result, or None on any failure)."""
    try:
        env = {**os.environ, "HOME": os.environ.get("HOME", "/home/trashpanda")}
        proc = subprocess.run(
            [_CLAUDE_BIN, "-p", prompt, "--output-format", "json",
             "--no-session-persistence", "--model", model,
             "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'],
            capture_output=True, text=True, timeout=timeout, env=env,
            stdin=subprocess.DEVNULL,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout.strip()).get("result", "")
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, json.JSONDecodeError, OSError):
        pass
    return None


def manage_position(mstate: dict, *, model: str = "haiku", timeout: int = 40) -> dict:
    """Ask Claude how to manage an open position. Returns a decision dict; on any
    failure returns {"action":"hold"} so the rule-based plan continues unchanged."""
    p = mstate
    prompt = f"""\
You are managing an OPEN spot-long position. Choose the single best action RIGHT NOW.

POSITION: {p.get('pair')} | entry {p.get('entry')} | current {p.get('current')} | \
unrealized {p.get('unrealized_pct')}% | qty {p.get('quantity')} | stop {p.get('stop')} | \
take_profit {p.get('take_profit')}
STRUCTURE: trend {p.get('trend')} | HTF 1h={p.get('htf_1h')} 4h={p.get('htf_4h')} | \
rsi {p.get('rsi')} | conviction {p.get('conviction')} | \
nearest_support {p.get('support')} | nearest_resistance {p.get('resistance')}
CURRENT PLAN: take_partial@{p.get('plan_take_pct')}% trail@{p.get('plan_trail_pct')}% \
adds_left {p.get('adds_left')}
NOTE: {p.get('note','')}

Respond with ONLY this JSON (no prose):
{_MANAGE_SHAPE}

Guidance (spot-long only):
- "exit": structure has broken down (lost support, HTF turned bearish) — get out.
- "take_partial": price at/into resistance with momentum fading — bank `fraction` (0.25-0.5).
- "tighten_trail": in good profit, lock gains — set `new_stop` just under the last higher-low.
- "add": clean pullback to support with trend intact and conviction holding — `fraction` 0.3-0.5.
- "hold": the current plan is appropriate — do nothing.
Prefer "hold" unless there's a clear reason. Keep reasoning to one sentence."""
    raw = _claude_call(prompt, model=model, timeout=timeout)
    if not raw:
        raw = _gemini_call(prompt, timeout=timeout)  # provider redundancy
    if not raw:
        return {"action": "hold", "reasoning": "no AI engine available — rule-based management"}
    try:
        text = raw.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        d = json.loads(text)
        action = str(d.get("action", "hold"))
        if action not in {"hold", "take_partial", "tighten_trail", "add", "exit"}:
            action = "hold"
        return {
            "action": action,
            "fraction": float(d.get("fraction") or 0.0),
            "new_stop": d.get("new_stop"),
            "reasoning": str(d.get("reasoning", ""))[:200],
        }
    except (ValueError, KeyError, json.JSONDecodeError):
        return {"action": "hold", "reasoning": "unparseable management response"}


_AGY_BIN = os.environ.get("AGY_BIN") or "/home/trashpanda/.local/bin/agy"
_GEMINI_COOLDOWN_UNTIL = 0.0   # back off when agy is unauthenticated/unavailable


def _gemini_call(prompt: str, *, model: "str | None" = None, timeout: int = 14) -> "str | None":
    """Additional AI brain via the Gemini `agy -p` CLI (OAuth — no API key).
    Used as a fallback when the Claude call fails, giving cross-PROVIDER
    redundancy (Google vs Anthropic) so an Anthropic outage doesn't drop us to
    rules. Returns text (JSON object extracted), or None on any failure.

    If agy is not logged in it prompts for an OAuth code and would hang; we feed
    DEVNULL so it fails fast, and a cooldown stops us retrying it every dispatch
    until the operator runs `agy` once to authenticate."""
    global _GEMINI_COOLDOWN_UNTIL
    if time.time() < _GEMINI_COOLDOWN_UNTIL or not os.path.exists(_AGY_BIN):
        return None
    args = [_AGY_BIN, "-p", prompt]
    if model:
        args += ["--model", model]
    try:
        env = {**os.environ, "HOME": os.environ.get("HOME", "/home/trashpanda")}
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                              env=env, stdin=subprocess.DEVNULL)
        blob = (proc.stdout or "") + (proc.stderr or "")
        if "Authentication required" in blob or "authentication timed out" in blob:
            _GEMINI_COOLDOWN_UNTIL = time.time() + 600   # not logged in — back off 10 min
            return None
        out = (proc.stdout or "").strip()
        if proc.returncode == 0 and out:
            if "{" in out and "}" in out:        # agy may wrap JSON in prose
                out = out[out.find("{"): out.rfind("}") + 1]
            return out or None
    except subprocess.TimeoutExpired:
        # Transient slowness (load), NOT a login problem — short backoff so Gemini
        # is available again quickly instead of dropping every event to rules for
        # 10 min. (The long 600s cooldown above is only for genuine auth failures.)
        _GEMINI_COOLDOWN_UNTIL = time.time() + 90
    except (subprocess.SubprocessError, OSError):
        pass
    return None


import dataclasses as _dataclasses


def _quick_parse(raw: "str | None") -> "tuple | None":
    """Light parse of a router JSON response → (allowed, action, direction, conf)."""
    if not raw:
        return None
    try:
        t = raw.strip()
        if t.startswith("```"):
            t = t.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        if not t.startswith("{") and "{" in t and "}" in t:
            t = t[t.find("{"): t.rfind("}") + 1]
        d = json.loads(t)
        return (bool(d.get("allowed_to_trade", False)), str(d.get("route_action", "no_trade")),
                str(d.get("direction", "neutral")), float(d.get("confidence") or 0.0))
    except (ValueError, KeyError, json.JSONDecodeError):
        return None


def route_consensus(state: dict, *, stack_id: str = "ai-router", feature_snapshot_id: str = "",
                    model: str = "haiku", timeout: int = 90) -> RouterDecision:
    """Run BOTH AI brains independently and combine — for higher-quality alerts on
    high-stakes (live) entries:
      • both ENTER, same direction → boost conviction (engine agreement)
      • primary ENTER, second says NO → veto (conservative — skip the entry)
      • second engine unavailable → degrade gracefully to the single decision
    Cross-provider agreement is a strong signal; disagreement is a strong caution."""
    primary = route(state, stack_id=stack_id, feature_snapshot_id=feature_snapshot_id,
                    model=model, timeout=timeout)
    # Only cross-check actual ENTRIES — no point spending a second AI call to
    # confirm a no_trade (keeps consensus cheap: second brain fires only on entries).
    if not (primary.allowed_to_trade and primary.route_action not in ("no_trade", "")):
        return primary
    primary_engine = next((c.split(":", 1)[1] for c in primary.reason_codes
                           if c.startswith("engine:")), "rule")
    if primary_engine == "rule":
        return primary  # no AI brain answered; nothing to cross-check

    # Independent second opinion from the OTHER provider.
    prompt = _build_prompt(state)
    if primary_engine == "gemini":
        second, second_engine = _quick_parse(_claude_call(prompt, model=model, timeout=timeout)), "claude"
    else:
        second, second_engine = _quick_parse(_gemini_call(prompt)), "gemini"

    if second is None:
        primary.reason_codes.append(f"consensus:unavailable({second_engine}_down)")
        return primary

    s_allowed, s_action, s_direction, s_conf = second
    p_enter = primary.allowed_to_trade and primary.route_action not in ("no_trade", "")
    s_enter = s_allowed and s_action not in ("no_trade", "")

    if p_enter and s_enter and (s_direction == primary.direction or primary.direction == "neutral"):
        boosted = min(1.0, (primary.final_score + s_conf) / 2.0 + 0.10)
        return _dataclasses.replace(
            primary, final_score=round(boosted, 4),
            reason_codes=primary.reason_codes + [f"consensus:agree({second_engine})"])
    if p_enter and not s_enter:
        return _dataclasses.replace(
            primary, allowed_to_trade=False, route_action="no_trade",
            reason_codes=primary.reason_codes + [f"consensus:veto({second_engine}_says_no)"])
    primary.reason_codes.append(f"consensus:{second_engine}_{'enter' if s_enter else 'no'}")
    return primary
