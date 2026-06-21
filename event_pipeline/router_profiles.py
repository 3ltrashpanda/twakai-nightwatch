from __future__ import annotations

import json
from pathlib import Path
from typing import Any


ROUTER_PROFILE_VERSION = 1
ALLOWED_DECISIONS = frozenset({"promote", "improve", "quarantine", "discard"})
ALLOWED_EXECUTION_MODES = frozenset({"paper", "shadow", "live"})


def load_router_profiles(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    validate_router_profiles(payload)
    return payload


def active_profile(payload: dict[str, Any], profile_name: str | None = None) -> dict[str, Any]:
    validate_router_profiles(payload)
    name = profile_name or str(payload.get("active_profile", ""))
    profiles = payload["profiles"]
    if name not in profiles:
        raise ValueError(f"unknown router profile: {name or '<missing>'}")
    profile = dict(profiles[name])
    profile["profile_name"] = name
    return profile


def validate_router_profiles(payload: dict[str, Any]) -> None:
    if payload.get("profile_version") != ROUTER_PROFILE_VERSION:
        raise ValueError(
            f"unsupported router profile version: {payload.get('profile_version')}"
        )
    _require_mapping(payload, "execution_boundary")
    _require_mapping(payload, "promotion_gates")
    _require_mapping(payload, "profiles")
    _require_mapping(payload, "pair_policy")

    execution = payload["execution_boundary"]
    mode = str(execution.get("default_mode", ""))
    if mode not in ALLOWED_EXECUTION_MODES:
        raise ValueError(f"invalid execution default_mode: {mode or '<missing>'}")
    if not execution.get("quote_required_before_order", False):
        raise ValueError("router profiles must require quote_required_before_order")
    if not execution.get("freqtrade_live_orders_disabled", False):
        raise ValueError("router profiles must keep freqtrade_live_orders_disabled true")
    if str(execution.get("live_order_signer", "")) != "twak":
        raise ValueError("router profiles must use twak as live_order_signer")

    gates = payload["promotion_gates"]
    for key in ("min_pair_strategy_trades", "min_fingerprint_occurrences"):
        value = int(gates.get(key, 0) or 0)
        if value <= 0:
            raise ValueError(f"promotion gate {key} must be positive")
    min_win_rate = float(gates.get("min_out_of_sample_win_rate", 0.0) or 0.0)
    if min_win_rate <= 0.5:
        raise ValueError("min_out_of_sample_win_rate must be greater than 0.5")
    if float(gates.get("min_profit_factor", 0.0) or 0.0) <= 1.0:
        raise ValueError("min_profit_factor must be greater than 1.0")

    profiles = payload["profiles"]
    active = str(payload.get("active_profile", ""))
    if active not in profiles:
        raise ValueError(f"active_profile is not defined: {active or '<missing>'}")
    for profile_name, profile in profiles.items():
        if not isinstance(profile, dict):
            raise ValueError(f"router profile {profile_name} must be an object")
        if not profile.get("enabled", False):
            continue
        _require_mapping(profile, "strategy_decisions", prefix=f"profile {profile_name}")
        decisions = profile["strategy_decisions"]
        for strategy_name, settings in decisions.items():
            if not isinstance(settings, dict):
                raise ValueError(
                    f"profile {profile_name} strategy {strategy_name} must be an object"
                )
            decision = str(settings.get("decision", ""))
            if decision not in ALLOWED_DECISIONS:
                raise ValueError(
                    f"profile {profile_name} strategy {strategy_name} has invalid decision"
                )
            multiplier = float(settings.get("score_multiplier", 1.0) or 0.0)
            if multiplier <= 0:
                raise ValueError(
                    f"profile {profile_name} strategy {strategy_name} multiplier must be positive"
                )
        profile_mode = str(profile.get("execution_mode", mode))
        if profile_mode not in ALLOWED_EXECUTION_MODES:
            raise ValueError(f"profile {profile_name} has invalid execution_mode")

    pair_policy = payload["pair_policy"]
    pairs = pair_policy.get("pairs", {})
    if not isinstance(pairs, dict) or not pairs:
        raise ValueError("pair_policy.pairs must be a non-empty object")
    for pair, settings in pairs.items():
        if not isinstance(settings, dict):
            raise ValueError(f"pair policy for {pair} must be an object")
        profile_name = str(settings.get("preferred_profile", ""))
        if profile_name and profile_name not in profiles:
            raise ValueError(f"pair {pair} references unknown profile {profile_name}")


def _require_mapping(payload: dict[str, Any], key: str, *, prefix: str = "router profiles") -> None:
    if not isinstance(payload.get(key), dict):
        raise ValueError(f"{prefix} requires object field {key}")
