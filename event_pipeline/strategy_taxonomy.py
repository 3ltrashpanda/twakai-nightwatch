from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class StrategyCategory:
    id: str
    label: str
    description: str


@dataclass(frozen=True)
class StrategyProfile:
    category: str
    family: str
    indicator_families: tuple[str, ...]
    description: str
    status: str = "active"


STRATEGY_CATEGORIES: dict[str, StrategyCategory] = {
    "level_reclaim": StrategyCategory(
        "level_reclaim",
        "Level Reclaim",
        "Trades support, VWAP, prior-low, and failed-breakdown reclaim behavior.",
    ),
    "breakout_structure": StrategyCategory(
        "breakout_structure",
        "Breakout Structure",
        "Trades confirmed range, channel, high-timeframe, and break-of-structure expansion.",
    ),
    "trend_continuation": StrategyCategory(
        "trend_continuation",
        "Trend Continuation",
        "Trades pullbacks and continuation while trend, momentum, and regime remain aligned.",
    ),
    "mean_reversion": StrategyCategory(
        "mean_reversion",
        "Mean Reversion",
        "Trades oversold or stretched prices back toward fair value with confirmation.",
    ),
    "volatility_squeeze": StrategyCategory(
        "volatility_squeeze",
        "Volatility Squeeze",
        "Trades compression-to-expansion transitions after volatility contraction.",
    ),
    "liquidity_volume": StrategyCategory(
        "liquidity_volume",
        "Liquidity Volume",
        "Trades volume, liquidity, derivative-flow, and impulse confirmation.",
    ),
    "primitive_confirmation": StrategyCategory(
        "primitive_confirmation",
        "Primitive Confirmation",
        "Small single-purpose indicator skills used as stack confirmations or tie-breakers.",
    ),
    "router_composite": StrategyCategory(
        "router_composite",
        "Router Composite",
        "Composite strategy shell that only executes routes selected by the active router.",
    ),
    "external_confirmation": StrategyCategory(
        "external_confirmation",
        "External Confirmation",
        "Non-entry skills that confirm or veto routes using external market, macro, or risk data.",
    ),
    "legacy_experimental": StrategyCategory(
        "legacy_experimental",
        "Legacy Experimental",
        "Imported legacy strategies that require normalization before promotion.",
    ),
    "adaptive": StrategyCategory(
        "adaptive",
        "Adaptive",
        "Unclassified adaptive skill pending taxonomy review.",
    ),
}


STRATEGY_PROFILES: dict[str, StrategyProfile] = {
    "EventLevelReclaim": StrategyProfile(
        "level_reclaim",
        "reclaim",
        ("vwap", "support_resistance", "market_structure", "momentum"),
        "Reclaims failed breakdowns, VWAP, and important support levels.",
    ),
    "EventRangeBreakout": StrategyProfile(
        "breakout_structure",
        "range_breakout",
        ("range", "channel", "market_structure", "volume"),
        "Trades confirmed range expansion and failed range traps.",
    ),
    "EventMomentumBreakout": StrategyProfile(
        "breakout_structure",
        "momentum_breakout",
        ("higher_highs", "vwap", "volume", "macd", "market_structure"),
        "Trades high-volume momentum expansion through important highs.",
    ),
    "EventTrendPullback": StrategyProfile(
        "trend_continuation",
        "trend_pullback",
        ("ema_stack", "vwap", "macd", "trend_regime"),
        "Trades pullbacks when trend and continuation evidence remain aligned.",
    ),
    "EventMeanReversion": StrategyProfile(
        "mean_reversion",
        "oversold_reclaim",
        ("rsi", "vwap", "support_resistance", "harmonic"),
        "Trades oversold reclaim setups back toward fair value.",
    ),
    "EventVolatilitySqueeze": StrategyProfile(
        "volatility_squeeze",
        "compression_release",
        ("bollinger_width", "range", "volume", "macd"),
        "Trades volatility compression releases with expansion confirmation.",
    ),
    "EventLiquidityImpulse": StrategyProfile(
        "liquidity_volume",
        "volume_impulse",
        ("relative_volume", "vwap", "range", "liquidity"),
        "Trades liquidity and relative-volume impulses after market confirmation.",
    ),
    "PrimitiveRsiReclaim": StrategyProfile(
        "primitive_confirmation",
        "rsi_reclaim",
        ("rsi", "bollinger", "support_resistance"),
        "Single-purpose RSI reclaim confirmation.",
    ),
    "PrimitiveVwapBounce": StrategyProfile(
        "primitive_confirmation",
        "vwap_bounce",
        ("vwap", "support_resistance"),
        "Single-purpose VWAP bounce or reclaim confirmation.",
    ),
    "PrimitiveEmaBounce": StrategyProfile(
        "primitive_confirmation",
        "ema_bounce",
        ("ema_stack", "trend_regime"),
        "Single-purpose EMA trend bounce confirmation.",
        status="needs_backtest_health",
    ),
    "PrimitiveSmaBounce": StrategyProfile(
        "primitive_confirmation",
        "sma_bounce",
        ("sma", "vwap"),
        "Single-purpose SMA bounce confirmation.",
        status="needs_backtest_health",
    ),
    "RoutedEventStrategy": StrategyProfile(
        "router_composite",
        "adaptive_router",
        ("router", "fingerprint", "stack_passport"),
        "Executes only router-approved strategy events through the control-plane boundary.",
    ),
    "IntradayMomentum": StrategyProfile(
        "legacy_experimental",
        "intraday_momentum",
        ("momentum", "legacy"),
        "Legacy intraday momentum strategy pending event-stack normalization.",
        status="legacy_review",
    ),
    "ScalpingMARibbon": StrategyProfile(
        "legacy_experimental",
        "ma_ribbon_scalp",
        ("moving_average", "legacy"),
        "Legacy moving-average ribbon scalper pending event-stack normalization.",
        status="legacy_review",
    ),
    "E0V1E_20231004_085308": StrategyProfile(
        "legacy_experimental",
        "legacy_e0v1e",
        ("legacy", "mixed_indicators"),
        "Imported E0V1E strategy pending naming, control, and backtest-health normalization.",
        status="legacy_review",
    ),
    "ElliotV5_SMA": StrategyProfile(
        "legacy_experimental",
        "elliot_sma",
        ("elliot", "sma", "legacy"),
        "Imported Elliot/SMA strategy pending event-stack normalization.",
        status="legacy_review",
    ),
    "GeneTrader_gen5_1734993636_5978": StrategyProfile(
        "legacy_experimental",
        "gene_trader",
        ("genetic", "legacy"),
        "Generated legacy strategy pending simplification and audit.",
        status="legacy_review",
    ),
}


RECOMMENDED_MISSING_STRATEGIES: tuple[dict[str, str], ...] = (
    {
        "name": "EventStructureBreakout",
        "category": "breakout_structure",
        "reason": "Dedicated BOS and CHoCH strategy using explicit market-structure events.",
    },
    {
        "name": "EventChannelReclaim",
        "category": "level_reclaim",
        "reason": "Dedicated channel-mid/support reclaim strategy for range-bound markets.",
    },
    {
        "name": "EventKeyLevelRetest",
        "category": "level_reclaim",
        "reason": "Breakout-retest strategy that waits for support confirmation after a level break.",
    },
)


def strategy_profile(strategy_name: str) -> StrategyProfile:
    return STRATEGY_PROFILES.get(
        strategy_name,
        StrategyProfile(
            "adaptive",
            "unclassified",
            ("unknown",),
            f"Trading skill backed by {strategy_name}.",
            status="needs_classification",
        ),
    )


def strategy_category(strategy_name: str) -> str:
    return strategy_profile(strategy_name).category


def strategy_description(strategy_name: str) -> str:
    return strategy_profile(strategy_name).description


def strategy_label(strategy_name: str) -> str:
    category = STRATEGY_CATEGORIES.get(strategy_category(strategy_name))
    return category.label if category else "Adaptive"
