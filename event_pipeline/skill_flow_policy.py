from __future__ import annotations

import json
from pathlib import Path

import pandas as pd


ENTRY_STAGES = frozenset({"price_action", "route_matrix", "execution_gate"})
STRATEGY_STAGE = {
    "EventLevelReclaim": "price_action",
    "EventMeanReversion": "price_action",
    "PrimitiveRsiReclaim": "price_action",
    "PrimitiveVwapBounce": "price_action",
    "PrimitiveEmaBounce": "price_action",
    "PrimitiveSmaBounce": "price_action",
    "EventMomentumBreakout": "route_matrix",
    "EventVolatilitySqueeze": "route_matrix",
    "EventRangeBreakout": "route_matrix",
    "EventTrendPullback": "route_matrix",
    "EventLiquidityImpulse": "confirmation_risk",
    "RoutedEventStrategy": "execution_gate",
}
DECISION_RANK = {"promote": 0, "improve": 1, "quarantine": 2, "discard": 3}


def apply_skill_flow_policy(
    routed_map: pd.DataFrame,
    *,
    skill_flow_file: Path | None = None,
    skill_registry_file: Path | None = None,
    router_profiles_file: Path | None = None,
    router_policy_proposals_file: Path | None = None,
) -> pd.DataFrame:
    if routed_map.empty:
        return routed_map
    flow = _read_json(skill_flow_file)
    registry = _read_json(skill_registry_file)
    profiles = _read_json(router_profiles_file)
    proposals = _read_json(router_policy_proposals_file).get("proposals", [])
    mode = str(flow.get("mode", "auto")).lower()
    if mode not in {"auto", "manual"}:
        mode = "auto"

    strategy_skills = _strategy_skill_lookup(registry)
    rows = []
    for row in routed_map.to_dict(orient="records"):
        pair = str(row.get("pair", ""))
        strategy = str(row.get("strategy_name", ""))
        assignment = (
            _manual_assignment(flow, strategy_skills, pair, strategy)
            if mode == "manual"
            else _auto_assignment(profiles, proposals, pair, strategy)
        )
        stage = assignment["stage"]
        row["skill_flow_mode"] = mode
        row["skill_flow_stage"] = stage
        row["skill_flow_rank"] = int(assignment["rank"])
        row["skill_flow_profile"] = assignment["profile"]
        row["skill_flow_reason"] = assignment["reason"]
        row["skill_flow_entry_stage"] = stage in ENTRY_STAGES
        if row.get("route_action") == "enable" and stage not in ENTRY_STAGES:
            row["route_action"] = "suppress"
            row["route_reason"] = "skill_flow_non_entry_stage"
        rows.append(row)

    result = pd.DataFrame(rows)
    return result.sort_values(
        ["pair", "route_action", "skill_flow_rank", "final_score"],
        ascending=[True, True, True, False],
    ).reset_index(drop=True)


def _manual_assignment(
    flow: dict,
    strategy_skills: dict[str, list[str]],
    pair: str,
    strategy: str,
) -> dict:
    stages = {}
    pair_stages = flow.get("pair_stages")
    if isinstance(pair_stages, dict):
        stages = pair_stages.get(pair, {})
    if not stages and str(flow.get("selected_pair", "")) == pair:
        stages = flow.get("stages", {})
    if not isinstance(stages, dict):
        stages = {}
    skill_ids = set(strategy_skills.get(strategy, []))
    best = None
    for stage, values in stages.items():
        if not isinstance(values, list):
            continue
        for index, skill_id in enumerate(values, start=1):
            candidate = str(skill_id.get("skill_id", "") if isinstance(skill_id, dict) else skill_id)
            if candidate in skill_ids:
                if best is None or index < best["rank"]:
                    best = {
                        "stage": str(stage),
                        "rank": index,
                        "profile": "manual",
                        "reason": "manual_skill_flow_rank",
                    }
    if best is not None:
        return best
    return {
        "stage": STRATEGY_STAGE.get(strategy, "route_matrix"),
        "rank": 999,
        "profile": "manual",
        "reason": "manual_flow_unassigned_fallback",
    }


def _auto_assignment(
    profiles: dict,
    proposals: list,
    pair: str,
    strategy: str,
) -> dict:
    proposal = next(
        (
            row for row in proposals
            if row.get("pair") == pair and row.get("strategy") == strategy
        ),
        None,
    )
    if proposal:
        return {
            "stage": _strategy_auto_stage(strategy, proposal),
            "rank": DECISION_RANK.get(str(proposal.get("decision", "")), 4),
            "profile": "auto_proposal",
            "reason": str(proposal.get("reason", "auto_router_policy_proposal")),
        }

    pair_policy = profiles.get("pair_policy", {}) if isinstance(profiles, dict) else {}
    profile_name = str(
        pair_policy.get("pairs", {})
        .get(pair, {})
        .get("preferred_profile")
        or pair_policy.get("default_preferred_profile")
        or profiles.get("active_profile")
        or ""
    )
    profile = profiles.get("profiles", {}).get(profile_name, {}) if isinstance(profiles, dict) else {}
    decisions = profile.get("strategy_decisions", {}) if isinstance(profile, dict) else {}
    strategy_names = list(decisions)
    settings = decisions.get(strategy, {})
    if settings:
        return {
            "stage": _strategy_auto_stage(strategy, settings),
            "rank": strategy_names.index(strategy) + 1 if strategy in strategy_names else 999,
            "profile": profile_name or "unprofiled",
            "reason": f"router_profile_{settings.get('decision', 'observe')}",
        }
    return {
        "stage": STRATEGY_STAGE.get(strategy, "route_matrix"),
        "rank": 999,
        "profile": profile_name or "unprofiled",
        "reason": "auto_flow_unprofiled_strategy",
    }


def _strategy_auto_stage(strategy: str, settings: dict) -> str:
    decision = str(settings.get("decision", "")).lower()
    if decision in {"promote", "improve"}:
        return "price_action" if "Reclaim" in strategy or "Reversion" in strategy else "route_matrix"
    return STRATEGY_STAGE.get(strategy, "route_matrix")


def _strategy_skill_lookup(registry) -> dict[str, list[str]]:
    rows = registry if isinstance(registry, list) else []
    lookup: dict[str, list[str]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        strategy = str(row.get("strategy", ""))
        skill_id = str(row.get("id", ""))
        if strategy and skill_id:
            lookup.setdefault(strategy, []).append(skill_id)
    return lookup


def _read_json(path: Path | None):
    if path is None:
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
