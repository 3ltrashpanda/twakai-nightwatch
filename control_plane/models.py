from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import IntEnum


class AutonomyLevel(IntEnum):
    OBSERVE = 0
    PAY = 1
    ARM = 2
    EXECUTE = 3

    @classmethod
    def parse(cls, value: str) -> "AutonomyLevel":
        try:
            return cls[value.strip().upper()]
        except KeyError as error:
            raise ValueError(f"unknown autonomy level: {value}") from error


@dataclass
class SalaryPolicy:
    daily_salary_usd: float = 1.00
    x402_daily_cap_usd: float = 0.25
    x402_per_call_cap_usd: float = 0.05
    execution_daily_cap_usd: float = 0.75
    profit_research_share: float = 0.10


@dataclass
class CompetitionPolicy:
    minimum_reserve_usd: float = 1.00
    minimum_daily_trades: int = 1
    objective: str = "maximize_net_profit"


@dataclass
class RiskPolicy:
    max_risk_per_trade_pct: float = 0.50
    max_daily_loss_pct: float = 2.00
    operational_drawdown_stop_pct: float = 10.00
    max_drawdown_pct: float = 15.00
    max_total_exposure_pct: float = 35.00
    max_open_positions: int = 2
    stop_loss_mode: str = "strategy_directed"
    max_strategy_stop_loss_pct: float = 5.00
    max_slippage_bps: int = 20
    minimum_confidence: float = 0.72
    loss_cooldown_minutes: int = 30


@dataclass
class ControlState:
    schema_version: int = 1
    autonomy_level: str = "observe"
    emergency_stop: bool = True
    live_execution_authorized: bool = False
    wallet_address: str = "0x4A16BE8fdA707F1D1C88309A3D0aC72fAB34b0d1"
    chain: str = "bsc"
    execution_provider: str = "twak"
    signing_provider: str = "twak_local_keystore"
    salary: SalaryPolicy = field(default_factory=SalaryPolicy)
    competition: CompetitionPolicy = field(default_factory=CompetitionPolicy)
    risk: RiskPolicy = field(default_factory=RiskPolicy)
    updated_at: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class HeartbeatProof:
    heartbeat_id: str
    created_at: int
    chain: str
    address: str
    autonomy_level: str
    emergency_stop: bool
    live_execution_authorized: bool
    route_generated_at: int
    market_data_at: int
    trade_intent_count: int
    daily_salary_usd: float
    x402_spent_today_usd: float
    execution_spent_today_usd: float
    message: str
    signature: str
    signed: bool

    def to_dict(self) -> dict:
        return asdict(self)
