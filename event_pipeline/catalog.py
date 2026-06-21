STRATEGY_EVENT_MAP = {
    "EventMomentumBreakout": (
        "event_high_7d_break",
        "event_bullish_bos",
        "event_channel_breakout",
        "event_vwap_reclaim",
        "event_macd_bull_cross",
        "event_volume_impulse",
        "event_range_expansion",
    ),
    "EventMeanReversion": (
        "event_rsi_reclaim_30",
        "event_low_24h_reclaim",
        "event_vwap_reclaim",
    ),
    "EventTrendPullback": (
        "event_ema_bull_stack",
        "event_macd_bull_cross",
        "event_vwap_reclaim",
    ),
    "EventVolatilitySqueeze": (
        "event_squeeze_release",
        "event_high_24h_break",
        "event_volume_impulse",
        "event_macd_bull_cross",
    ),
    "EventLevelReclaim": (
        "event_pivot_reclaim",
        "event_failed_breakdown_reclaim",
        "event_channel_mid_reclaim",
        "event_bullish_choch",
        "event_vwap_reclaim",
    ),
    "EventLiquidityImpulse": (
        "event_volume_impulse",
        "event_vwap_reclaim",
        "event_range_expansion",
    ),
    "EventRangeBreakout": (
        "event_range_breakout",
        "event_channel_breakout",
        "event_bullish_bos",
        "event_failed_range_breakdown_reclaim",
        "event_failed_range_breakout_rejection",
    ),
    "PrimitiveRsiReclaim": (
        "event_rsi_reclaim_30",
        "rsi_40_reclaim",
        "event_bb_lower_reclaim",
    ),
    "PrimitiveVwapBounce": (
        "event_vwap_reclaim",
        "vwap_touch",
        "event_vwap_loss",
    ),
    "PrimitiveEmaBounce": (
        "event_ema_bull_stack",
        "ema_21_touch",
        "ema_50_reclaim",
    ),
    "PrimitiveSmaBounce": (
        "sma_20_touch",
        "sma_50_reclaim",
        "event_vwap_reclaim",
    ),
}
