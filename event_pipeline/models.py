from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field


@dataclass
class FeatureSnapshot:
    """Per-candle indicator state shared across all strategy scorers and the router.

    Captured from the last completed candle of a market frame so every strategy
    reads the same computed values without re-deriving them independently.
    """

    snapshot_id: str
    pair: str
    timeframe: str
    timestamp: int
    # Price
    close: float
    # Trend indicators
    ema_12: float | None = None
    ema_21: float | None = None
    ema_50: float | None = None
    ema_200: float | None = None
    # Momentum
    rsi: float | None = None
    adx: float | None = None
    macd: float | None = None
    macd_signal: float | None = None
    # Volatility
    atr: float | None = None
    bb_width: float | None = None
    # Volume / VWAP
    rolling_vwap: float | None = None
    rel_volume: float | None = None
    # Structure
    swing_high: bool = False
    swing_low: bool = False
    structure_high: float | None = None
    structure_low: float | None = None
    nearest_support: float | None = None
    nearest_resistance: float | None = None
    # Regime labels (derived from indicator combinations)
    trend_regime: str = "neutral"          # "bull" | "bear" | "neutral"
    volatility_regime: str = "normal_vol"  # "high_vol" | "low_vol" | "normal_vol"
    cycle_phase: str = "balance"           # "compression" | "expansion" | "discount" | "markup" | "balance"
    market_structure_context: str = "channel_mid"
    # Derived scores for router use
    trend_strength: float = 0.0   # 0–1; mapped from ADX / 50
    chop_score: float = 0.0       # 0–1; inverse of trend_strength

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_last_candle(cls, pair: str, timeframe: str, row: dict, snapshot_id: str = "") -> "FeatureSnapshot":
        """Build from the last-candle dict extracted from a strategy indicator dataframe."""
        import uuid
        sid = snapshot_id or str(uuid.uuid4())[:16]
        adx = row.get("adx") or 0.0
        trend_strength = min(float(adx) / 50.0, 1.0) if adx else 0.0
        return cls(
            snapshot_id=sid,
            pair=pair,
            timeframe=timeframe,
            timestamp=int(row.get("date", 0)) if not isinstance(row.get("date"), int) else row["date"],
            close=float(row.get("close", 0.0)),
            ema_12=row.get("ema_12"),
            ema_21=row.get("ema_21"),
            ema_50=row.get("ema_50"),
            ema_200=row.get("ema_200"),
            rsi=row.get("rsi"),
            adx=adx,
            macd=row.get("macd"),
            macd_signal=row.get("macdsignal"),
            atr=row.get("atr"),
            bb_width=row.get("bb_width"),
            rolling_vwap=row.get("rolling_vwap"),
            rel_volume=row.get("rel_volume"),
            swing_high=bool(row.get("swing_high", False)),
            swing_low=bool(row.get("swing_low", False)),
            structure_high=row.get("structure_high"),
            structure_low=row.get("structure_low"),
            nearest_support=row.get("nearest_support"),
            nearest_resistance=row.get("nearest_resistance"),
            trend_regime=row.get("trend_regime", "neutral"),
            volatility_regime=row.get("volatility_regime", "normal_vol"),
            cycle_phase=row.get("cycle_phase", "balance"),
            market_structure_context=row.get("market_structure_context", "channel_mid"),
            trend_strength=trend_strength,
            chop_score=1.0 - trend_strength,
        )


@dataclass
class RouterDecision:
    """Typed output of the router for one stack+pair combination.

    Unifies StackSignal (enter/hold) and NoTradeDecision (reject) into a single
    contract so callers never need to handle two different return types.
    """

    decision_id: str
    stack_id: str
    pair: str
    timeframe: str
    # True when the router allows a trade to proceed toward TradeIntent
    allowed_to_trade: bool
    # "enter" | "scale_in" | "scale_out" | "exit" | "hold" | "no_trade"
    route_action: str
    # "long" | "short" | "neutral" | "avoid"
    direction: str
    # 0–1 composite score
    final_score: float
    feature_snapshot_id: str = ""
    selected_strategy: str = ""
    reason_codes: list[str] = field(default_factory=list)
    # strategy_name -> reason it was rejected
    rejected_strategies: dict[str, str] = field(default_factory=dict)
    participating_strategies: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    best_entry: float | None = None
    stop_price: float | None = None
    take_profit_price: float | None = None
    expected_r_multiple: float = 0.0
    generated_at: int = field(default_factory=lambda: int(time.time()))

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_stack_signal(cls, sig: "StackSignal", decision_id: str = "", feature_snapshot_id: str = "") -> "RouterDecision":
        import uuid
        did = decision_id or str(uuid.uuid4())[:16]
        return cls(
            decision_id=did,
            stack_id=sig.stack_id,
            pair=sig.pair,
            timeframe=sig.timeframe,
            allowed_to_trade=sig.action in ("enter", "scale_in"),
            route_action=sig.action,
            direction=sig.direction,
            final_score=sig.confidence,
            feature_snapshot_id=feature_snapshot_id,
            reason_codes=list(sig.reason_codes),
            participating_strategies=list(sig.participating_strategies),
            conflicts=list(sig.conflicts),
            best_entry=sig.best_entry,
            stop_price=sig.stop_price,
            take_profit_price=sig.take_profit_price,
            expected_r_multiple=sig.expected_r_multiple,
            generated_at=sig.generated_at or int(time.time()),
        )

    @classmethod
    def from_no_trade(cls, ntd: "NoTradeDecision", decision_id: str = "", feature_snapshot_id: str = "") -> "RouterDecision":
        import uuid
        did = decision_id or str(uuid.uuid4())[:16]
        return cls(
            decision_id=did,
            stack_id=ntd.stack_id,
            pair=ntd.pair,
            timeframe=ntd.timeframe,
            allowed_to_trade=False,
            route_action="no_trade",
            direction="avoid",
            final_score=ntd.confidence,
            feature_snapshot_id=feature_snapshot_id,
            reason_codes=list(ntd.reasons),
            generated_at=ntd.generated_at or int(time.time()),
        )


@dataclass(frozen=True)
class TechnicalEvent:
    pair: str
    timeframe: str
    timestamp: int
    event_name: str
    close: float
    strength: float
    rel_volume: float
    rsi: float
    adx: float


@dataclass(frozen=True)
class EventReaction:
    pair: str
    timeframe: str
    timestamp: int
    event_name: str
    forward_return_3: float
    forward_return_12: float
    forward_return_24: float
    max_favorable_excursion_12: float
    max_adverse_excursion_12: float


@dataclass(frozen=True)
class StrategyFingerprint:
    strategy_name: str
    pair: str
    timeframe: str
    score: float
    active_events: int
    supporting_events: int


@dataclass
class StrategySignal:
    """Typed signal emitted by one strategy for one pair/timeframe."""

    strategy_name: str
    pair: str
    timeframe: str
    # "long" | "short" | "neutral" | "avoid"
    direction: str
    # 0–1; computed from price_action_score, fingerprint rank, and sample size
    confidence: float
    # "breakout" | "rejection" | "pullback" | "trend-follow" |
    # "mean-reversion" | "momentum" | "volatility-expansion" | "unknown"
    entry_type: str
    generated_at: int
    reason_codes: list[str] = field(default_factory=list)
    conflict_tags: list[str] = field(default_factory=list)
    indicator_dependencies: list[str] = field(default_factory=list)
    matched_events: list[str] = field(default_factory=list)
    proposed_entry: float | None = None
    stop_price: float | None = None
    take_profit_price: float | None = None
    invalidation_level: float | None = None
    expected_r_multiple: float = 0.0
    ttl_seconds: int = 3600
    risk_notes: str = ""
    route_action: str = ""
    route_reason: str = ""
    price_action_score: float = 0.0
    final_score: float = 0.0
    price_action_occurrences: int = 0
    fingerprint_reaction_label: str = ""
    fingerprint_rank_score: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class StackSignal:
    """Aggregated signal for a stack+pair after conflict resolution."""

    stack_id: str
    stack_name: str
    pair: str
    timeframe: str
    # "enter" | "scale_in" | "scale_out" | "exit" | "hold" | "no_trade"
    action: str
    direction: str
    confidence: float
    conflict_policy: str
    participating_strategies: list[str] = field(default_factory=list)
    eligible_signals: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    reason_codes: list[str] = field(default_factory=list)
    best_entry: float | None = None
    stop_price: float | None = None
    take_profit_price: float | None = None
    expected_r_multiple: float = 0.0
    generated_at: int = 0
    source_signals: list[StrategySignal] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("source_signals", None)
        return d


@dataclass
class NoTradeDecision:
    """Explicit record of a rejected signal with reasons."""

    stack_id: str
    pair: str
    timeframe: str
    reasons: list[str] = field(default_factory=list)
    conflict_score: float = 0.0
    confidence: float = 0.0
    generated_at: int = 0
    source_signals: list[StrategySignal] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("source_signals", None)
        return d


@dataclass
class PairFingerprint:
    """Live state snapshot for a pair/timeframe used by scanner and router."""

    pair: str
    timeframe: str
    # "low" | "normal" | "high" | "extreme"
    volatility_regime: str = "normal"
    # "thin" | "normal" | "deep"
    liquidity_regime: str = "normal"
    # "uptrend" | "downtrend" | "neutral" | "choppy"
    trend_state: str = "neutral"
    # "ranging" | "trending" | "breakout" | "breakdown"
    range_state: str = "ranging"
    nearest_support: float | None = None
    nearest_resistance: float | None = None
    recent_rejected_levels: list[float] = field(default_factory=list)
    recent_breakout_levels: list[float] = field(default_factory=list)
    channel_slope: float = 0.0
    channel_high: float | None = None
    channel_low: float | None = None
    # indicator_name -> adherence_score (0-1)
    indicator_adherence_scores: dict[str, float] = field(default_factory=dict)
    # strategy_name -> {win_rate, profit_factor, trade_count}
    strategy_historical_performance: dict[str, dict] = field(default_factory=dict)
    last_updated: int = 0
    current_price: float | None = None
    rsi: float | None = None
    atr: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BacktestRunSummary:
    """Stored summary of one backtest run for comparison and stack attribution."""

    run_id: str
    strategy: str
    timeframe: str
    pairs: list[str] = field(default_factory=list)
    timerange: str = ""
    stack_id: str | None = None
    total_return: float = 0.0
    win_rate: float = 0.0
    profit_factor: float = 0.0
    max_drawdown: float = 0.0
    avg_r: float = 0.0
    expectancy: float = 0.0
    trade_count: int = 0
    avg_hold_time_bars: float = 0.0
    best_trade_pct: float = 0.0
    worst_trade_pct: float = 0.0
    config_snapshot: dict = field(default_factory=dict)
    created_at: int = 0

    def to_dict(self) -> dict:
        return asdict(self)
