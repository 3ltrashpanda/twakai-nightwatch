from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import re
from pathlib import Path

from event_pipeline.catalog import STRATEGY_EVENT_MAP


POLICY_VERSION = 1
ALLOWED_DECISIONS = frozenset({"promote", "improve", "quarantine", "discard"})
DEFAULT_DECISION = "quarantine"


@dataclass(frozen=True)
class StrategyPolicy:
    policy_version: int
    policy_id: str
    source_text: str
    default_decision: str
    strategies: dict[str, dict[str, str]]

    def to_dict(self) -> dict:
        return asdict(self)


def compile_strategy_policy(text: str) -> StrategyPolicy:
    normalized = " ".join(text.strip().split())
    if not normalized:
        raise ValueError("strategy policy text is empty")

    decisions: dict[str, dict[str, str]] = {}
    default_decision = DEFAULT_DECISION
    clauses = [
        clause.strip()
        for clause in re.split(r"[;\n]+", text)
        if clause.strip()
    ]
    for clause in clauses:
        default_match = re.fullmatch(
            r"default(?:\s+decision)?\s+(?:is\s+)?"
            r"(promote|improve|quarantine|discard)",
            clause,
            flags=re.IGNORECASE,
        )
        if default_match:
            default_decision = default_match.group(1).lower()
            continue

        decision_match = re.fullmatch(
            r"(promote|improve|quarantine|discard)\s+(.+)",
            clause,
            flags=re.IGNORECASE,
        )
        if not decision_match:
            raise ValueError(f"unsupported policy directive: {clause}")
        decision = decision_match.group(1).lower()
        strategy_names = _parse_strategy_names(decision_match.group(2))
        for strategy_name in strategy_names:
            previous = decisions.get(strategy_name)
            if previous and previous["decision"] != decision:
                raise ValueError(
                    f"conflicting decisions for {strategy_name}: "
                    f"{previous['decision']} and {decision}"
                )
            decisions[strategy_name] = {"decision": decision}

    all_decisions = {
        strategy_name: decisions.get(
            strategy_name,
            {"decision": default_decision},
        )
        for strategy_name in sorted(STRATEGY_EVENT_MAP)
    }
    material = json.dumps(
        {
            "policy_version": POLICY_VERSION,
            "source_text": normalized,
            "default_decision": default_decision,
            "strategies": all_decisions,
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    policy_id = hashlib.sha256(material.encode("ascii")).hexdigest()[:24]
    return StrategyPolicy(
        policy_version=POLICY_VERSION,
        policy_id=policy_id,
        source_text=normalized,
        default_decision=default_decision,
        strategies=all_decisions,
    )


def load_strategy_policy(path: Path | None) -> dict[str, dict]:
    if path is None or not path.exists():
        return {}
    if path.suffix.lower() == ".json":
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("policy_version") != POLICY_VERSION:
            raise ValueError(
                f"unsupported strategy policy version: "
                f"{payload.get('policy_version')}"
            )
        strategies = payload.get("strategies")
        if not isinstance(strategies, dict):
            raise ValueError("strategy policy JSON requires a strategies object")
        _validate_decisions(strategies)
        router_policy = dict(strategies)
        pair_overrides = payload.get("pair_overrides", {})
        if pair_overrides:
            if not isinstance(pair_overrides, dict):
                raise ValueError("strategy policy pair_overrides must be an object")
            for pair, overrides in pair_overrides.items():
                if not isinstance(overrides, dict):
                    raise ValueError(f"pair override for {pair} must be an object")
                _validate_decisions(overrides, allow_partial=True)
            router_policy["__pair_overrides__"] = pair_overrides
        return router_policy

    import pandas as pd

    policy = pd.read_csv(path)
    if policy.empty or "strategy" not in policy.columns:
        return {}
    strategies = policy.set_index("strategy").to_dict(orient="index")
    _validate_decisions(strategies)
    return strategies


def write_strategy_policy(path: Path, policy: StrategyPolicy) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(policy.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="ascii",
    )


def _parse_strategy_names(text: str) -> list[str]:
    aliases = {name.lower(): name for name in STRATEGY_EVENT_MAP}
    names = [
        name.strip()
        for name in re.split(r"\s*(?:,|\band\b)\s*", text, flags=re.IGNORECASE)
        if name.strip()
    ]
    if not names:
        raise ValueError("policy directive does not name a strategy")
    resolved = []
    for name in names:
        strategy_name = aliases.get(name.lower())
        if strategy_name is None:
            raise ValueError(f"unknown strategy in policy: {name}")
        resolved.append(strategy_name)
    return resolved


def _validate_decisions(strategies: dict[str, dict], *, allow_partial: bool = False) -> None:
    unknown = set(strategies) - set(STRATEGY_EVENT_MAP)
    if unknown:
        raise ValueError(
            "unknown strategies in policy: " + ", ".join(sorted(unknown))
        )
    for strategy_name, settings in strategies.items():
        if allow_partial and "decision" not in settings:
            continue
        decision = str(settings.get("decision", "")).lower()
        if decision not in ALLOWED_DECISIONS:
            raise ValueError(
                f"invalid decision for {strategy_name}: {decision or '<missing>'}"
            )
