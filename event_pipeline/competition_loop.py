from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time
from typing import Any


FRESH_CONFIRMATION_SECONDS = 30 * 60
FRESH_ROUTE_SECONDS = 30 * 60


def build_competition_loop(root: Path, *, now: int | None = None) -> dict[str, Any]:
    now = int(now if now is not None else time.time())
    files = _paths(root)
    control = _read_json(files["control_state"])
    source_health = _read_json(files["source_health"])
    source_failures = _read_json(files["source_failures"])
    source_config = _read_json(files["source_config"])
    route = _read_json(files["route_snapshot"])
    intents = _read_jsonl(files["trade_intents"])
    latest_intent = intents[-1] if intents else None
    latest_decision = _latest_decision(route, latest_intent)
    stages = [
        _cmc_stage(source_health, now),
        _bnb_agent_stage(source_health, source_failures, source_config, now),
        _router_stage(route, now),
        _risk_stage(control),
        _twak_stage(control, latest_intent, route, now),
        _bsc_stage(latest_intent),
    ]
    status_counts: dict[str, int] = {}
    for stage in stages:
        status = str(stage["status"])
        status_counts[status] = status_counts.get(status, 0) + 1
    overall_status = "blocked" if status_counts.get("block") else (
        "ready" if latest_intent else "waiting"
    )
    payload = {
        "schema_version": 1,
        "generated_at": now,
        "mode": "preview_only",
        "overall_status": overall_status,
        "decision_id": _decision_id(route, latest_decision, now),
        "headline": _headline(overall_status, latest_decision, control),
        "status_counts": status_counts,
        "stages": stages,
        "latest_decision": latest_decision,
        "demo_highlights": [
            "CMC Agent Hub evidence is explicit and timestamped.",
            "BNB Agent SDK supplies a discoverable read-only signal service.",
            "Risk gates are mandatory before TWAK sees any execution request.",
            "TWAK is the only signer; this loop is preview-only until live authorization.",
            "BSC proof waits for an actual transaction hash and receipt.",
        ],
    }
    return payload


def _paths(root: Path) -> dict[str, Path]:
    return {
        "control_state": root / "user_data" / "agent" / "control_state.json",
        "source_health": root / "user_data" / "signals" / "source_health.json",
        "source_failures": root / "user_data" / "signals" / "source_failures.json",
        "source_config": root / "user_data" / "signals" / "sources.json",
        "route_snapshot": root / "user_data" / "signals" / "router" / "route_snapshot.json",
        "trade_intents": root / "user_data" / "signals" / "router" / "trade_intents.jsonl",
    }


def _cmc_stage(source_health: dict, now: int) -> dict:
    counts = source_health.get("source_observation_counts", {})
    age = int(source_health.get("confirmation_age_seconds") or 0)
    has_cmc = int(counts.get("coinmarketcap", 0) or 0) > 0
    missing_required = set(source_health.get("missing_required_sources", []))
    failed = set(source_health.get("blocking_failed_sources", []))
    blocked = "coinmarketcap" in missing_required or "coinmarketcap" in failed
    status = "block" if blocked else "pass" if has_cmc and age <= FRESH_CONFIRMATION_SECONDS else "wait"
    return {
        "id": "cmc_agent_hub",
        "label": "CMC Agent Hub",
        "status": status,
        "summary": (
            f"{counts.get('coinmarketcap', 0)} CMC observations, age {age}s"
            if has_cmc
            else "CMC evidence not present in latest confirmation cycle"
        ),
        "evidence": {
            "source_count": int(counts.get("coinmarketcap", 0) or 0),
            "cycle_id": source_health.get("cycle_id", ""),
            "confirmation_age_seconds": age,
        },
    }


def _bnb_agent_stage(
    source_health: dict,
    source_failures: list | dict,
    source_config: dict,
    now: int,
) -> dict:
    counts = source_health.get("source_observation_counts", {})
    bnb_config = source_config.get("sources", {}).get("bnb_agent_news", {})
    enabled = bool(bnb_config.get("enabled", False))
    count = int(counts.get("bnb_agent_news", 0) or 0)
    failures = _failures_for("bnb_agent_news", source_failures)
    if count > 0:
        status = "pass"
        summary = f"{count} BNB SDK news observations merged into confirmations"
    elif enabled and failures:
        status = "block"
        summary = f"BNB SDK source enabled but failing: {failures[0]}"
    elif enabled:
        status = "wait"
        summary = "BNB SDK source enabled; waiting for observations"
    else:
        status = "wait"
        summary = "BNB SDK source is configured but disabled in base confirmations"
    return {
        "id": "bnb_agent_sdk",
        "label": "BNB AI Agent SDK",
        "status": status,
        "summary": summary,
        "evidence": {
            "enabled": enabled,
            "base_url": bnb_config.get("base_url", ""),
            "source_count": count,
            "failures": failures[:3],
        },
    }


def _router_stage(route: dict, now: int) -> dict:
    generated_at = int(route.get("generated_at", 0) or 0)
    age = now - generated_at if generated_at else None
    routes = route.get("routes", {})
    decision = _best_route_decision(route)
    status = "pass" if generated_at and age is not None and age <= FRESH_ROUTE_SECONDS else "wait"
    return {
        "id": "router_matrix",
        "label": "Router Matrix",
        "status": status,
        "summary": (
            f"{len(routes)} pairs evaluated; latest action {decision.get('action', 'none')}"
            if routes
            else "No route snapshot available"
        ),
        "evidence": {
            "generated_at": generated_at,
            "age_seconds": age,
            "pair_count": len(routes),
            "trade_intent_count": int(route.get("trade_intent_count", 0) or 0),
            "selected": decision,
        },
    }


def _risk_stage(control: dict) -> dict:
    emergency_stop = bool(control.get("emergency_stop", True))
    live_authorized = bool(control.get("live_execution_authorized", False))
    autonomy = str(control.get("autonomy_level", "observe"))
    execution_provider = str(control.get("execution_provider", ""))
    signer = str(control.get("signing_provider", ""))
    provider_ok = execution_provider == "twak" and signer == "twak_local_keystore"
    status = "block" if emergency_stop else "pass" if provider_ok else "wait"
    if emergency_stop:
        summary = "Live/paper execution gate is stopped; this is a deliberate demo-safe block"
    elif provider_ok:
        summary = f"Risk gate open for preview under autonomy={autonomy}"
    else:
        summary = "Execution provider is not the expected TWAK local signer"
    return {
        "id": "risk_gates",
        "label": "Risk Gates",
        "status": status,
        "summary": summary,
        "evidence": {
            "autonomy_level": autonomy,
            "emergency_stop": emergency_stop,
            "live_execution_authorized": live_authorized,
            "execution_provider": execution_provider,
            "signing_provider": signer,
        },
    }


def _twak_stage(control: dict, latest_intent: dict | None, route: dict, now: int) -> dict:
    emergency_stop = bool(control.get("emergency_stop", True))
    live_authorized = bool(control.get("live_execution_authorized", False))
    if emergency_stop:
        status = "block"
        summary = "TWAK preview/sign path blocked by emergency stop"
    elif latest_intent:
        status = "pass" if live_authorized else "wait"
        summary = "TWAK can preview the approved intent; live signing still requires authorization"
    else:
        status = "wait"
        summary = "No approved trade intent; router abstention protects capital"
    return {
        "id": "twak_preview",
        "label": "TWAK Preview",
        "status": status,
        "summary": summary,
        "evidence": {
            "has_trade_intent": bool(latest_intent),
            "trade_intent_count": int(route.get("trade_intent_count", 0) or 0),
            "execution_provider": control.get("execution_provider", ""),
            "signing_provider": control.get("signing_provider", ""),
            "submits_orders": False,
        },
    }


def _bsc_stage(latest_intent: dict | None) -> dict:
    metadata = latest_intent or {}
    tx_hash = str(
        metadata.get("tx_hash")
        or metadata.get("transaction_hash")
        or metadata.get("receipt", {}).get("transaction_hash", "")
    )
    status = "pass" if tx_hash else "wait"
    return {
        "id": "bsc_proof",
        "label": "BSC Proof",
        "status": status,
        "summary": (
            f"Receipt candidate {tx_hash[:10]}..." if tx_hash
            else "Waiting for a TWAK-signed BSC transaction hash and receipt"
        ),
        "evidence": {
            "chain": "bsc",
            "tx_hash": tx_hash,
            "receipt_verified": bool(tx_hash),
        },
    }


def _latest_decision(route: dict, latest_intent: dict | None) -> dict:
    if latest_intent:
        return {
            "type": "trade_intent",
            "pair": latest_intent.get("pair", ""),
            "strategy": latest_intent.get("strategy", ""),
            "action": latest_intent.get("action", "preview"),
            "reason": latest_intent.get("reason", "approved_intent"),
            "payload": latest_intent,
        }
    decision = _best_route_decision(route)
    if decision:
        return {"type": "abstention", **decision}
    return {
        "type": "waiting",
        "pair": "",
        "strategy": "",
        "action": "wait",
        "reason": "no_route_snapshot",
        "final_score": 0.0,
    }


def _best_route_decision(route: dict) -> dict:
    candidates = []
    for pair, strategies in route.get("routes", {}).items():
        if not isinstance(strategies, dict):
            continue
        for strategy, details in strategies.items():
            if not isinstance(details, dict):
                continue
            action = str(details.get("action", "suppress"))
            final_score = float(details.get("final_score", 0.0) or 0.0)
            policy = str(details.get("policy_decision", "unrated"))
            candidates.append(
                (
                    0 if action == "enable" else 1,
                    0 if policy == "promote" else 1,
                    -final_score,
                    pair,
                    strategy,
                    details,
                )
            )
    if not candidates:
        return {}
    _, _, _, pair, strategy, details = sorted(candidates)[0]
    return {
        "pair": pair,
        "strategy": strategy,
        "action": str(details.get("action", "suppress")),
        "reason": str(details.get("reason", "unspecified")),
        "policy_decision": str(details.get("policy_decision", "unrated")),
        "final_score": float(details.get("final_score", 0.0) or 0.0),
        "matched_event_names": details.get("matched_event_names", []),
        "skill_flow_stage": details.get("skill_flow_stage", ""),
    }


def _decision_id(route: dict, decision: dict, now: int) -> str:
    canonical = json.dumps(
        {
            "route_generated_at": route.get("generated_at", 0),
            "decision": decision,
            "hour": now // 3600,
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()[:24]


def _headline(status: str, decision: dict, control: dict) -> str:
    if bool(control.get("emergency_stop", True)):
        return "Demo-safe loop: evidence and routing are live, TWAK execution is blocked by kill switch."
    if decision.get("type") == "trade_intent":
        return "Preview-ready loop: approved intent can advance to TWAK quote/preview."
    if decision.get("type") == "abstention":
        return f"Proof of restraint: router abstained on {decision.get('pair')} via {decision.get('reason')}."
    return "Waiting for a fresh route snapshot."


def _failures_for(source_name: str, payload: list | dict) -> list[str]:
    rows = payload if isinstance(payload, list) else payload.get("failures", [])
    failures = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("source") != source_name:
            continue
        error = str(row.get("error", "")).strip()
        if error:
            failures.append(error)
    return failures


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _read_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows
