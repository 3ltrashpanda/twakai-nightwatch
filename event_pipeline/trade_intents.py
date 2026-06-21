from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
from pathlib import Path
import json

import pandas as pd

from event_pipeline.confirmation_sources.base import pair_symbol


@dataclass(frozen=True)
class TradeIntent:
    intent_id: str
    pair: str
    symbol: str
    side: str
    strategy_name: str
    chain: str
    token_contract: str
    trust_wallet_asset_id: str
    route_action: str
    route_reason: str
    final_score: float
    price_action_score: float
    confirmation_score: float
    risk_score: float
    max_notional_usd: float
    max_slippage_bps: int
    mode: str
    evidence: dict
    # Signal-layer fields — optional; populated when emitted via signal_layer
    direction: str = "long"
    confidence: float = 0.0
    entry_type: str = "unknown"
    stop_price: float | None = None
    take_profit_price: float | None = None
    invalidation_level: float | None = None
    expected_r_multiple: float = 0.0
    ttl_seconds: int = 3600
    reason_codes: tuple[str, ...] = field(default_factory=tuple)
    conflict_tags: tuple[str, ...] = field(default_factory=tuple)
    stack_id: str | None = None
    signal_id: str | None = None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["reason_codes"] = list(d["reason_codes"])
        d["conflict_tags"] = list(d["conflict_tags"])
        return d


def build_trade_intents(
    routed_map: pd.DataFrame,
    confirmations: pd.DataFrame,
    *,
    market_data_at: int,
    generated_at: int,
    config: dict | None = None,
    competition_config: dict | None = None,
) -> list[TradeIntent]:
    if routed_map.empty:
        return []
    config = config or {}
    settings = config.get("trade_intents", {})
    enabled_actions = set(settings.get("enabled_actions", ["enable"]))
    chain = str(settings.get("chain", "bsc"))
    mode = str(settings.get("mode", "paper"))
    max_notional_usd = float(settings.get("max_notional_usd", 25.0))
    max_slippage_bps = int(settings.get("max_slippage_bps", 50))
    contracts = config.get("bsc_contracts", {})
    asset_ids = config.get("trust_wallet_asset_ids", {})
    competition_config = competition_config or {}
    eligible_symbols = {
        str(symbol).upper()
        for symbol in competition_config.get("eligible_symbols", [])
    }
    confirmation_lookup = (
        confirmations.set_index("pair").to_dict(orient="index")
        if not confirmations.empty
        else {}
    )
    intents: list[TradeIntent] = []
    for row in routed_map.to_dict(orient="records"):
        if str(row.get("route_action")) not in enabled_actions:
            continue
        pair = str(row["pair"])
        symbol = pair_symbol(pair)
        if (
            competition_config.get("require_token_allowlist", False)
            and symbol not in eligible_symbols
        ):
            continue
        contract = str(contracts.get(symbol, ""))
        asset_id = str(asset_ids.get(symbol, ""))
        if not contract or not asset_id:
            continue
        confirmation = confirmation_lookup.get(pair, {})
        evidence = {
            "market_data_at": market_data_at,
            "generated_at": generated_at,
            "active_event_names": _split_names(row.get("active_event_names")),
            "matched_event_names": _split_names(row.get("matched_event_names")),
            "price_action_occurrences": int(row.get("price_action_occurrences", 0)),
            "policy_decision": str(row.get("policy_decision", "unrated")),
            "skill_flow_mode": str(row.get("skill_flow_mode", "")),
            "skill_flow_stage": str(row.get("skill_flow_stage", "")),
            "skill_flow_rank": int(row.get("skill_flow_rank", 0) or 0),
            "skill_flow_profile": str(row.get("skill_flow_profile", "")),
            "skill_flow_reason": str(row.get("skill_flow_reason", "")),
            "risk_gate": config.get("_risk_gate", {}),
            "source_count": int(confirmation.get("source_count", 0) or 0),
            "confirmation_timestamp": int(confirmation.get("timestamp", 0) or 0),
        }
        intent = TradeIntent(
            intent_id=_intent_id(pair, str(row["strategy_name"]), generated_at, evidence),
            pair=pair,
            symbol=symbol,
            side="long",
            strategy_name=str(row["strategy_name"]),
            chain=chain,
            token_contract=contract,
            trust_wallet_asset_id=asset_id,
            route_action=str(row["route_action"]),
            route_reason=str(row["route_reason"]),
            final_score=float(row["final_score"]),
            price_action_score=float(row["price_action_score"]),
            confirmation_score=float(row["confirmation_score"]),
            risk_score=float(confirmation.get("risk_score", 0.0) or 0.0),
            max_notional_usd=max_notional_usd,
            max_slippage_bps=max_slippage_bps,
            mode=mode,
            evidence=evidence,
        )
        intents.append(intent)
    return intents


def load_competition_config(path: Path | None) -> dict:
    if path is None or not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _split_names(value) -> list[str]:
    return [name for name in str(value or "").split(",") if name]


def _intent_id(pair: str, strategy_name: str, generated_at: int, evidence: dict) -> str:
    material = "|".join(
        [
            pair,
            strategy_name,
            str(generated_at),
            ",".join(evidence["matched_event_names"]),
            str(evidence["price_action_occurrences"]),
        ]
    )
    return hashlib.sha256(material.encode("ascii")).hexdigest()[:24]
