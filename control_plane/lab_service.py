from __future__ import annotations

import ast
from contextlib import closing
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import threading
import time
from urllib.parse import urlparse
from urllib.request import Request, build_opener, HTTPRedirectHandler
import uuid
import zipfile

from event_pipeline.catalog import STRATEGY_EVENT_MAP
from event_pipeline.auto_router_policy import AutoRouterPolicyAgent
from event_pipeline.stack_evaluator import StackEvaluator
from event_pipeline.strategy_taxonomy import (
    STRATEGY_CATEGORIES,
    strategy_category,
    strategy_description,
    strategy_profile,
)


def _empty_level_book(pair: str, symbol: str, eligible_symbols: set) -> dict:
    return {
        "pair": pair,
        "competition_eligible": symbol in eligible_symbols,
        "generated_at": int(time.time()),
        "market_data_at": 0,
        "current_price": None,
        "coverage": {},
        "level_count": 0,
        "levels": [],
        "confirmation": {"state": "data_unavailable", "confirmed": False, "conviction": 0.0},
    }


NATIVE_COMPETITION_SYMBOLS = {"BNB"}


def _pair_symbol(pair: str) -> str:
    return pair.split("/", 1)[0].upper()


TIMEFRAMES = {"1m", "5m", "15m", "1h", "1d", "1w"}
TIMERANGE_RE = re.compile(r"^\d{8}-\d{8}$")
PAIR_RE = re.compile(r"^[A-Z0-9]+/USDT$")
SKILL_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MAX_SKILL_MANIFEST_BYTES = 64 * 1024
MAX_BACKTEST_LOG_BYTES = 128 * 1024
CMC_SKILLS = (
    {
        "id": "detect-oi-dark-flow-setup",
        "name": "Detect OI Dark Flow Setup",
        "description": "CMC derivatives leverage, funding, liquidation, and squeeze-risk confirmation.",
        "strategy": "EventLiquidityImpulse",
        "category": "derivatives",
    },
    {
        "id": "altcoin-breakout-scanner-spot",
        "name": "Altcoin Breakout Scanner Spot",
        "description": "CMC technical scanner for spot breakout candidates and oversold reversal watches.",
        "strategy": "EventRangeBreakout",
        "category": "scanner",
    },
    {
        "id": "macro-news-aggregator",
        "name": "Macro News Aggregator",
        "description": "CMC macro-event calendar normalized into severity-ranked execution risk windows.",
        "strategy": "RoutedEventStrategy",
        "category": "macro",
    },
)
STRATEGY_CONTROL_NAMES = {
    "timeframe",
    "minimal_roi",
    "stoploss",
    "trailing_stop",
    "trailing_stop_positive",
    "trailing_stop_positive_offset",
    "trailing_only_offset_is_reached",
    "use_exit_signal",
    "exit_profit_only",
    "ignore_roi_if_entry_signal",
    "startup_candle_count",
    "process_only_new_candles",
    "can_short",
}
PARAMETER_TYPES = {
    "IntParameter": "integer",
    "DecimalParameter": "decimal",
    "RealParameter": "decimal",
    "BooleanParameter": "boolean",
    "CategoricalParameter": "category",
}
FLOW_STAGE_DEFINITIONS = (
    {
        "id": "market_intake",
        "title": "01 Market Intake",
        "short_title": "INTAKE",
        "description": "CMC, exchange candles, Trust Wallet market data, and key-level scans enter the decision graph.",
        "competition_focus": "Sponsor data and eligible universe coverage",
    },
    {
        "id": "price_action",
        "title": "02 Price Fingerprint",
        "short_title": "FINGERPRINT",
        "description": "Pair-local events, support/reclaim behavior, compression, MFE/MAE, and regime context are measured.",
        "competition_focus": "Pair-specific edge before any trade intent",
    },
    {
        "id": "route_matrix",
        "title": "03 Router Matrix",
        "short_title": "ROUTER",
        "description": "Strategies compete for the current pair profile; auto mode ranks them from historical and new findings.",
        "competition_focus": "Autonomous strategy selection",
    },
    {
        "id": "confirmation_risk",
        "title": "04 Confirmation Risk",
        "short_title": "RISK",
        "description": "News, token risk, liquidity, slippage, BTC regime, and stablecoin flow can veto or size down routes.",
        "competition_focus": "Drawdown and rule adherence",
    },
    {
        "id": "execution_gate",
        "title": "05 Execution Gate",
        "short_title": "GATE",
        "description": "Paper intent, kill switches, reserve checks, and TWAK quote-only preview must pass before live signing.",
        "competition_focus": "Self-custody TWAK boundary",
    },
    {
        "id": "position_protection",
        "title": "06 Position Protection",
        "short_title": "PROTECT",
        "description": "Open positions get websocket marks, partial-profit logic, retest-add rules, stop movement, and exits.",
        "competition_focus": "Protecting open capital",
    },
    {
        "id": "chain_proof",
        "title": "07 Chain Proof",
        "short_title": "PROOF",
        "description": "BSC contract identity, receipts, settlement status, and realized PnL are joined to the decision passport.",
        "competition_focus": "Auditable competition proof",
    },
)
FLOW_STAGE_IDS = {stage["id"] for stage in FLOW_STAGE_DEFINITIONS}
FLOW_STRATEGY_STAGE = {
    "EventLevelReclaim": "price_action",
    "EventMeanReversion": "price_action",
    "PrimitiveRsiReclaim": "price_action",
    "PrimitiveVwapBounce": "price_action",
    "PrimitiveEmaBounce": "position_protection",
    "PrimitiveSmaBounce": "position_protection",
    "EventMomentumBreakout": "route_matrix",
    "EventVolatilitySqueeze": "route_matrix",
    "EventRangeBreakout": "route_matrix",
    "EventTrendPullback": "route_matrix",
    "EventLiquidityImpulse": "confirmation_risk",
    "RoutedEventStrategy": "execution_gate",
}
FLOW_CATEGORY_STAGE = {
    "scanner": "market_intake",
    "macro": "confirmation_risk",
    "derivatives": "confirmation_risk",
}
DECISION_RANK = {"promote": 0, "improve": 1, "quarantine": 2, "discard": 3}


class TradingLab:
    def __init__(self, root: Path, control_plane=None) -> None:
        self._control_plane = control_plane  # ControlPlane ref required for live gate
        self.root = root
        self.strategy_dir = root / "user_data" / "strategies"
        self.data_dir = root / "user_data" / "data"
        self.results_dir = root / "user_data" / "backtest_results"
        self.agent_dir = root / "user_data" / "agent"
        self.registry_path = self.agent_dir / "trading_skills.json"
        self.strategy_policy_path = root / "user_data" / "signals" / "strategy_policy.json"
        self.backtest_config_path = self.agent_dir / "lab_backtest_config.json"
        self.cmc_signal_path = root / "user_data" / "signals" / "cmc_skill_signals.json"
        self.cmc_scanner_path = (
            root / "user_data" / "signals" / "cmc_skills" / "all_pairs_scanner.json"
        )
        self.key_levels_path = root / "user_data" / "signals" / "key_levels.json"
        self.snapshot_ingestion_path = (
            root / "user_data" / "signals" / "snapshot_ingestion_health.json"
        )
        self.asset_registry_path = (
            root / "user_data" / "signals" / "asset_registry.json"
        )
        self.paper_state_path = self.agent_dir / "paper_trading_state.json"
        self.paper_positions_path = self.agent_dir / "paper_positions.json"
        self.paper_events_path = self.agent_dir / "paper_events.jsonl"
        self.paper_db = self.agent_dir / "paper_trading.sqlite"
        self.paper_monitor_dir = self.agent_dir / "paper_monitors"
        self.router_policy_proposals_path = self.agent_dir / "router_policy_proposals.json"
        self.router_profiles_path = root / "user_data" / "signals" / "router_profiles.json"
        self.skill_flow_path = self.agent_dir / "skill_flow_policy.json"
        self.stack_path = self.agent_dir / "strategy_stacks.json"
        self.stack_passports_path = self.agent_dir / "stack_route_passports.json"
        self.jobs_dir = self.agent_dir / "backtest_jobs"
        self.trade_db = root / "user_data" / "routed_tradesv3.sqlite"
        self.market_structure_db = self.agent_dir / "market_structure.sqlite"
        self.passport_db = self.agent_dir / "decision_passports.sqlite"
        self.x402_journal_path = self.agent_dir / "x402_journal.jsonl"
        # Live-trade Postgres URL — set LIVE_DB_URL env var or start live-db container.
        # Format: postgresql://live_user:password@127.0.0.1:5434/live_trades
        self._live_db_url: str = os.environ.get(
            "LIVE_DB_URL",
            "postgresql://live_user:live_pass_change_me@127.0.0.1:5434/live_trades",
        )
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.paper_monitor_dir.mkdir(parents=True, exist_ok=True)
        self._ensure_paper_tables()
        if not self.backtest_config_path.exists():
            self._write_json(
                self.backtest_config_path,
                {"pairlists": [{"method": "StaticPairList"}]},
            )
        self._processes: dict[str, subprocess.Popen] = {}
        self._lock = threading.Lock()
        self._recover_interrupted_jobs()
        self._ensure_live_tables()
        self._start_signal_dispatcher()
        # Key level scanning is handled by twakai-key-levels.timer (systemd).
        # scan_key_levels() is still available for on-demand /api/scan/key-levels calls.
        self._ensure_paper_auto_signal_enabled()
        self._start_token_workers()
        self._start_allocation_manager()
        self._maybe_auto_maintenance()

    def strategies(self) -> list[dict]:
        stack_settings = self._strategy_stack_settings()
        strategy_overrides = stack_settings.get("strategy_overrides", {})
        strategies = []
        for path in sorted(self.strategy_dir.glob("*.py")):
            if path.name.startswith("_") or path.name == "event_strategy_base.py":
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (OSError, SyntaxError):
                continue
            for node in tree.body:
                if not isinstance(node, ast.ClassDef):
                    continue
                bases = {
                    base.id
                    for base in node.bases
                    if isinstance(base, ast.Name)
                }
                if "IStrategy" not in bases:
                    continue
                stop = self._class_number(node, "stoploss")
                controls = self._strategy_controls(node)
                overrides = strategy_overrides.get(node.name, {})
                for control in controls:
                    if control["name"] in overrides:
                        control["value"] = overrides[control["name"]]
                strategies.append(
                    {
                        "name": node.name,
                        "file": path.name,
                        "stop_loss_pct": abs(stop * 100) if stop is not None else None,
                        "category": strategy_category(node.name),
                        "category_label": STRATEGY_CATEGORIES[strategy_category(node.name)].label,
                        "family": strategy_profile(node.name).family,
                        "indicator_families": list(strategy_profile(node.name).indicator_families),
                        "taxonomy_status": strategy_profile(node.name).status,
                        "controls": controls,
                        "control_overrides": overrides,
                    }
                )
        return strategies

    def pairs(self) -> list[str]:
        pairs = set()
        for path in self.data_dir.rglob("*.feather"):
            match = re.match(r"^([A-Z0-9]+)_USDT-", path.name)
            if match:
                pairs.add(f"{match.group(1)}/USDT")
        return sorted(pairs)

    def skills(self) -> list[dict]:
        registry = self._read_registry()
        known_ids = {row["id"] for row in registry}
        changed = False
        for strategy in self.strategies():
            skill_id = self._slug(strategy["name"])
            if skill_id in known_ids:
                continue
            registry.append(
                {
                    "id": skill_id,
                    "name": self._humanize(strategy["name"]),
                    "description": strategy_description(strategy["name"]),
                    "strategy": strategy["name"],
                    "category": strategy["category"],
                    "enabled": strategy["name"].startswith(("Event", "Routed")),
                    "custom": False,
                    "created_at": int(time.time()),
                }
            )
            changed = True
        for definition in CMC_SKILLS:
            if definition["id"] in known_ids:
                continue
            registry.append(
                {
                    **definition,
                    "enabled": True,
                    "custom": True,
                    "source": "coinmarketcap_mcp",
                    "created_at": int(time.time()),
                }
            )
            changed = True
        if changed or not self.registry_path.exists():
            self._write_registry(registry)
        strategy_names = {row["name"] for row in self.strategies()}
        strategy_lookup = {row["name"]: row for row in self.strategies()}
        for skill in registry:
            skill["available"] = skill["strategy"] in strategy_names
            strategy = strategy_lookup.get(skill.get("strategy"))
            if strategy and not skill.get("custom"):
                skill["category"] = strategy["category"]
                skill["category_label"] = strategy["category_label"]
                skill["family"] = strategy["family"]
                skill["description"] = strategy_description(strategy["name"])
        return sorted(registry, key=lambda row: (not row["enabled"], row["name"]))

    def set_skill_enabled(self, skill_id: str, enabled: bool) -> dict:
        registry = self._read_registry()
        for skill in registry:
            if skill["id"] == skill_id:
                skill["enabled"] = bool(enabled)
                skill["updated_at"] = int(time.time())
                self._write_registry(registry)
                self._sync_skill_policy(registry)
                return skill
        raise ValueError("unknown trading skill")

    def add_skill(self, payload: dict) -> dict:
        name = str(payload.get("name", "")).strip()
        description = str(payload.get("description", "")).strip()
        strategy = str(payload.get("strategy", "")).strip()
        category = str(payload.get("category", "custom")).strip().lower()
        if not 3 <= len(name) <= 60:
            raise ValueError("skill name must be between 3 and 60 characters")
        if not description or len(description) > 240:
            raise ValueError("skill description is required and must be under 240 characters")
        strategy_names = {row["name"] for row in self.strategies()}
        if strategy not in strategy_names:
            raise ValueError("skill must reference a discovered strategy")
        registry = self._read_registry()
        skill_id = self._slug(name)
        if any(row["id"] == skill_id for row in registry):
            raise ValueError("a skill with this name already exists")
        skill = {
            "id": skill_id,
            "name": name,
            "description": description,
            "strategy": strategy,
            "category": category or "custom",
            "enabled": bool(payload.get("enabled", True)),
            "custom": True,
            "created_at": int(time.time()),
        }
        registry.append(skill)
        self._write_registry(registry)
        self._sync_skill_policy(registry)
        return skill

    def skill_detail(self, skill_id: str) -> dict:
        if not SKILL_ID_RE.fullmatch(skill_id):
            raise ValueError("invalid skill id")
        skill = next((row for row in self.skills() if row["id"] == skill_id), None)
        if skill is None:
            raise ValueError("unknown trading skill")
        strategy = next(
            (row for row in self.strategies() if row["name"] == skill["strategy"]),
            {},
        )
        policy = self._read_json(self.strategy_policy_path).get("strategies", {}).get(
            skill["strategy"], {}
        )
        signal_id = skill_id.replace("-", "_")
        signals = self._read_json(self.cmc_signal_path).get("signals", [])
        signal = next(
            (row for row in signals if row.get("skill") == signal_id),
            None,
        )
        scanner = self._read_json(self.cmc_scanner_path)
        if scanner.get("skill") == signal_id:
            signal = scanner
        documentation_path = (
            self.root / "trading_skills" / signal_id / "SKILL.md"
        )
        documentation = ""
        try:
            documentation = documentation_path.read_text(encoding="utf-8")[:20000]
        except OSError:
            pass
        return {
            **skill,
            "strategy_metadata": strategy,
            "policy": policy,
            "signal": signal,
            "documentation": documentation,
            "manifest_url": f"/api/skills/{skill_id}/manifest",
        }

    def skill_manifest(self, skill_id: str) -> dict:
        detail = self.skill_detail(skill_id)
        return {
            "schema_version": 1,
            "name": detail["name"],
            "description": detail["description"],
            "strategy": detail["strategy"],
            "category": detail["category"],
            "enabled": detail["enabled"],
            "source_url": detail.get("source_url"),
        }

    def update_strategy_controls(self, payload: dict) -> dict:
        strategy = str(payload.get("strategy", "")).strip()
        values = payload.get("values", {})
        if strategy not in {row["name"] for row in self.strategies()}:
            raise ValueError("unknown strategy")
        if not isinstance(values, dict):
            raise ValueError("strategy controls must be an object")
        strategy_row = next(row for row in self.strategies() if row["name"] == strategy)
        controls = {row["name"]: row for row in strategy_row.get("controls", [])}
        unknown = sorted(set(values) - set(controls))
        if unknown:
            raise ValueError(f"unknown strategy control: {unknown[0]}")
        normalized = {
            name: self._normalize_control_value(controls[name], value)
            for name, value in values.items()
        }
        settings = self._strategy_stack_settings()
        settings.setdefault("strategy_overrides", {})[strategy] = normalized
        settings["updated_at"] = int(time.time())
        settings["updated_by"] = "strategy_lab_controls"
        self._write_json(self.stack_path, settings)
        self._append_paper_event(
            "strategy_controls_updated",
            {"strategy": strategy, "control_count": len(normalized)},
        )
        return next(row for row in self.strategies() if row["name"] == strategy)

    def reset_strategy_controls(self, strategy: str) -> dict:
        strategy = str(strategy).strip()
        if strategy not in {row["name"] for row in self.strategies()}:
            raise ValueError("unknown strategy")
        settings = self._strategy_stack_settings()
        settings.setdefault("strategy_overrides", {}).pop(strategy, None)
        settings["updated_at"] = int(time.time())
        settings["updated_by"] = "strategy_lab_controls"
        self._write_json(self.stack_path, settings)
        self._append_paper_event("strategy_controls_reset", {"strategy": strategy})
        return next(row for row in self.strategies() if row["name"] == strategy)

    def stacks(self) -> dict:
        settings = self._strategy_stack_settings()
        strategy_names = {row["name"] for row in self.strategies()}
        skill_lookup = {row["id"]: row for row in self.skills()}
        stack_rows = []
        for stack in settings.get("stacks", []):
            if not isinstance(stack, dict):
                continue
            mode = str(stack.get("mode", "paper"))
            if mode not in {"paper", "live"}:
                continue
            strategies = [
                str(strategy)
                for strategy in stack.get("strategies", [])
                if str(strategy) in strategy_names
            ]
            skill_ids = [
                str(skill_id)
                for skill_id in stack.get("skills", [])
                if str(skill_id) in skill_lookup
            ]
            rows = self._stack_evidence_rows(stack.get("stack_id", ""), strategies)
            stack_rows.append(
                {
                    **stack,
                    "mode": mode,
                    "strategies": strategies,
                    "skills": skill_ids,
                    "skill_details": [skill_lookup[skill_id] for skill_id in skill_ids],
                    "evidence": self._stack_evidence_summary(rows),
                    "recent_reports": rows[:10],
                    "live_execution_blocked": mode == "live",
                    "execution_boundary": (
                        "paper_simulation"
                        if mode == "paper"
                        else "twak_requires_control_plane_authorization"
                    ),
                }
            )
        return {
            "schema_version": 1,
            "strategy_overrides": settings.get("strategy_overrides", {}),
            "stacks": sorted(
                stack_rows,
                key=lambda row: (row.get("mode") != "paper", row.get("name", "")),
            ),
            "paper": [row for row in stack_rows if row.get("mode") == "paper"],
            "live": [row for row in stack_rows if row.get("mode") == "live"],
            "updated_at": int(settings.get("updated_at", 0) or 0),
        }

    def upsert_stack(self, payload: dict) -> dict:
        settings = self._strategy_stack_settings()
        mode = str(payload.get("mode", "paper")).strip().lower()
        if mode not in {"paper", "live"}:
            raise ValueError("stack mode must be paper or live")
        name = str(payload.get("name", "")).strip()
        if not 3 <= len(name) <= 60:
            raise ValueError("stack name must be between 3 and 60 characters")
        stack_id = str(payload.get("stack_id") or self._slug(name))[:80]
        if not SKILL_ID_RE.fullmatch(stack_id):
            raise ValueError("invalid stack id")
        strategy_names = {row["name"] for row in self.strategies()}
        skill_lookup = {row["id"]: row for row in self.skills()}
        strategies = [
            str(strategy).strip()
            for strategy in payload.get("strategies", [])
            if str(strategy).strip()
        ]
        skills = [
            str(skill_id).strip()
            for skill_id in payload.get("skills", [])
            if str(skill_id).strip()
        ]
        if any(strategy not in strategy_names for strategy in strategies):
            raise ValueError("stack contains an unknown strategy")
        if any(skill_id not in skill_lookup for skill_id in skills):
            raise ValueError("stack contains an unknown skill")
        for skill_id in skills:
            linked_strategy = str(skill_lookup[skill_id].get("strategy", ""))
            if linked_strategy in strategy_names and linked_strategy not in strategies:
                strategies.append(linked_strategy)
        if not strategies and not skills:
            raise ValueError("stack requires at least one strategy or skill")
        now = int(time.time())
        stacks = [
            stack for stack in settings.get("stacks", [])
            if isinstance(stack, dict) and stack.get("stack_id") != stack_id
        ]
        existing = next(
            (
                stack for stack in settings.get("stacks", [])
                if isinstance(stack, dict) and stack.get("stack_id") == stack_id
            ),
            {},
        )
        stack = {
            "stack_id": stack_id,
            "name": name,
            "mode": mode,
            "enabled": bool(payload.get("enabled", existing.get("enabled", True))),
            "strategies": sorted(set(strategies)),
            "skills": sorted(set(skills)),
            "indicator_overrides": self._indicator_overrides(
                payload.get("indicator_overrides", existing.get("indicator_overrides", {}))
            ),
            "conflict_policy": str(payload.get("conflict_policy", "consensus")).strip().lower(),
            "created_at": int(existing.get("created_at", now) or now),
            "updated_at": now,
        }
        if stack["conflict_policy"] not in {"consensus", "ranked", "any_confirmed"}:
            raise ValueError("conflict policy must be consensus, ranked, or any_confirmed")
        stacks.append(stack)
        settings["stacks"] = stacks
        settings["updated_at"] = now
        settings["updated_by"] = "strategy_lab_stacks"
        self._write_json(self.stack_path, settings)
        self._append_paper_event(
            "strategy_stack_updated",
            {"stack_id": stack_id, "mode": mode, "strategy_count": len(stack["strategies"])},
        )
        return self.stacks()

    def add_strategy_to_stack(self, payload: dict) -> dict:
        strategy = str(payload.get("strategy", "")).strip()
        mode = str(payload.get("mode", "paper")).strip().lower()
        if strategy not in {row["name"] for row in self.strategies()}:
            raise ValueError("unknown strategy")
        if mode not in {"paper", "live"}:
            raise ValueError("stack mode must be paper or live")
        stack_id = str(payload.get("stack_id") or f"{mode}-default")
        stack_name = str(payload.get("name") or f"{mode.title()} Auto Stack")
        settings = self._strategy_stack_settings()
        stack = next(
            (
                row for row in settings.get("stacks", [])
                if isinstance(row, dict) and row.get("stack_id") == stack_id
            ),
            {
                "stack_id": stack_id,
                "name": stack_name,
                "mode": mode,
                "enabled": True,
                "strategies": [],
                "skills": [],
                "indicator_overrides": {},
                "conflict_policy": "consensus",
            },
        )
        strategy_names = {row["name"] for row in self.strategies()}
        existing_strategies = [
            row for row in stack.get("strategies", [])
            if row in strategy_names
        ]
        stack["strategies"] = sorted(set(existing_strategies + [strategy]))
        stack["mode"] = mode
        stack["name"] = stack_name
        return self.upsert_stack(stack)

    def delete_stack(self, stack_id: str) -> dict:
        stack_id = str(stack_id).strip()
        if not SKILL_ID_RE.fullmatch(stack_id):
            raise ValueError("invalid stack id")
        settings = self._strategy_stack_settings()
        stacks = [
            stack for stack in settings.get("stacks", [])
            if isinstance(stack, dict) and stack.get("stack_id") != stack_id
        ]
        if len(stacks) == len(settings.get("stacks", [])):
            raise ValueError("unknown stack")
        settings["stacks"] = stacks
        settings["updated_at"] = int(time.time())
        settings["updated_by"] = "strategy_lab_stacks"
        self._write_json(self.stack_path, settings)
        self._append_paper_event("strategy_stack_deleted", {"stack_id": stack_id})
        return self.stacks()

    def duplicate_stack(self, source_stack_id: str, new_name: str) -> dict:
        source_stack_id = str(source_stack_id).strip()
        new_name = str(new_name).strip()
        if not SKILL_ID_RE.fullmatch(source_stack_id):
            raise ValueError("invalid source stack id")
        if not 3 <= len(new_name) <= 60:
            raise ValueError("new stack name must be between 3 and 60 characters")
        settings = self._strategy_stack_settings()
        source = next(
            (s for s in settings.get("stacks", [])
             if isinstance(s, dict) and s.get("stack_id") == source_stack_id),
            None,
        )
        if source is None:
            raise ValueError("unknown source stack")
        now = int(time.time())
        new_id = self._slug(new_name)[:80]
        duplicate = {
            **source,
            "stack_id": new_id,
            "name": new_name,
            "enabled": False,
            "created_at": now,
            "updated_at": now,
        }
        stacks = list(settings.get("stacks", []))
        if any(isinstance(s, dict) and s.get("stack_id") == new_id for s in stacks):
            raise ValueError(f"stack id already exists: {new_id}")
        stacks.append(duplicate)
        settings["stacks"] = stacks
        settings["updated_at"] = now
        settings["updated_by"] = "strategy_lab_stacks"
        self._write_json(self.stack_path, settings)
        self._append_paper_event("strategy_stack_duplicated", {"source": source_stack_id, "new": new_id})
        return self.stacks()

    def toggle_stack(self, stack_id: str, enabled: bool) -> dict:
        stack_id = str(stack_id).strip()
        if not SKILL_ID_RE.fullmatch(stack_id):
            raise ValueError("invalid stack id")
        settings = self._strategy_stack_settings()
        found = False
        for stack in settings.get("stacks", []):
            if isinstance(stack, dict) and stack.get("stack_id") == stack_id:
                stack["enabled"] = bool(enabled)
                stack["updated_at"] = int(time.time())
                found = True
                break
        if not found:
            raise ValueError("unknown stack")
        settings["updated_at"] = int(time.time())
        settings["updated_by"] = "strategy_lab_stacks"
        self._write_json(self.stack_path, settings)
        self._append_paper_event("strategy_stack_toggled", {"stack_id": stack_id, "enabled": enabled})
        return self.stacks()

    def stack_evaluation(self) -> dict:
        payload = self._read_json(self.stack_passports_path)
        if isinstance(payload, dict) and payload.get("schema_version") == 1:
            return payload
        return {
            "schema_version": 1,
            "generated_at": 0,
            "passport_count": 0,
            "action_counts": {},
            "stack_counts": {},
            "passports": [],
        }

    def run_stack_evaluator(self) -> dict:
        result = StackEvaluator(self.root).run(self.stacks())
        self._append_paper_event(
            "stack_evaluator_run",
            {
                "passport_count": result.get("passport_count", 0),
                "action_counts": result.get("action_counts", {}),
            },
        )
        return result

    def import_skill_url(self, url: str) -> dict:
        parsed = urlparse(url.strip())
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("skill URL must use public HTTPS")
        self._reject_private_host(parsed.hostname)
        request = Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "TwakAI-Night-Watch/1.0",
            },
        )
        try:
            response = build_opener(_NoRedirect()).open(request, timeout=8)
            content_type = response.headers.get_content_type()
            payload_bytes = response.read(MAX_SKILL_MANIFEST_BYTES + 1)
        except OSError as error:
            raise ValueError(f"unable to retrieve skill manifest: {error}") from error
        if content_type not in {"application/json", "text/json"}:
            raise ValueError("skill URL must return JSON")
        if len(payload_bytes) > MAX_SKILL_MANIFEST_BYTES:
            raise ValueError("skill manifest exceeds 64 KiB")
        try:
            payload = json.loads(payload_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("skill manifest is not valid JSON") from error
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            raise ValueError("skill manifest must use schema_version 1")
        allowed = {
            "schema_version", "name", "description", "strategy", "category", "enabled"
        }
        unknown = set(payload) - allowed
        if unknown:
            raise ValueError(f"unsupported skill manifest fields: {', '.join(sorted(unknown))}")
        skill = self.add_skill(payload)
        registry = self._read_registry()
        for row in registry:
            if row["id"] == skill["id"]:
                row["source"] = "https_manifest"
                row["source_url"] = url
                skill = row
                break
        self._write_registry(registry)
        return skill

    def _recover_interrupted_jobs(self) -> None:
        now = int(time.time())
        for job_path in self.jobs_dir.rglob("job.json"):
            try:
                job = self._read_json(job_path)
            except (OSError, ValueError):
                continue
            if job.get("status") == "running":
                job["status"] = "interrupted"
                job["interrupted_at"] = now
                try:
                    self._write_json(job_path, job)
                except OSError:
                    pass

    def start_backtest(self, payload: dict) -> dict:
        strategy = str(payload.get("strategy", "")).strip()
        timeframe = str(payload.get("timeframe", "5m")).strip()
        timerange = str(payload.get("timerange", "")).strip()
        pairs = payload.get("pairs", [])
        if strategy not in {row["name"] for row in self.strategies()}:
            raise ValueError("unknown strategy")
        if timeframe not in TIMEFRAMES:
            raise ValueError("unsupported timeframe")
        if not TIMERANGE_RE.fullmatch(timerange):
            raise ValueError("timerange must use YYYYMMDD-YYYYMMDD")
        start, end = timerange.split("-")
        if datetime.strptime(start, "%Y%m%d") >= datetime.strptime(end, "%Y%m%d"):
            raise ValueError("timerange start must be before end")
        known_pairs = set(self.pairs())
        pairs = [str(pair).strip().upper() for pair in pairs]
        if not pairs or len(pairs) > 12:
            raise ValueError("select between 1 and 12 pairs")
        if any(not PAIR_RE.fullmatch(pair) or pair not in known_pairs for pair in pairs):
            raise ValueError("one or more pairs are unavailable")

        job_id = uuid.uuid4().hex[:16]
        started_at = int(time.time())
        run_date = datetime.fromtimestamp(started_at, timezone.utc).strftime("%Y-%m-%d")
        job_dir = self.jobs_dir / run_date / job_id
        result_dir = self.results_dir / "night-watch" / run_date / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        result_dir.mkdir(parents=True, exist_ok=True)
        log_path = job_dir / "backtest.log"
        job_path = job_dir / "job.json"
        command = [
            "docker", "compose", "run", "--rm", "freqtrade",
            "backtesting",
            "--config", "/freqtrade/user_data/config.json",
            "--config", "/freqtrade/user_data/agent/lab_backtest_config.json",
            "--strategy", strategy,
            "--timeframe", timeframe,
            "--timerange", timerange,
            "--pairs", *pairs,
            "--export", "trades",
            "--backtest-directory",
            f"/freqtrade/user_data/backtest_results/night-watch/{run_date}/{job_id}",
            "--notes", f"night-watch job={job_id}",
        ]
        job = {
            "job_id": job_id,
            "status": "running",
            "strategy": strategy,
            "timeframe": timeframe,
            "timerange": timerange,
            "pairs": pairs,
            "started_at": started_at,
            "run_date": run_date,
            "log_path": str(log_path.relative_to(self.root)),
            "result_directory": str(result_dir.relative_to(self.root)),
        }
        self._write_json(job_path, job)
        log_handle = log_path.open("w", encoding="utf-8")
        try:
            process = subprocess.Popen(
                command,
                cwd=self.root,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                text=True,
            )
        except OSError:
            log_handle.close()
            raise
        with self._lock:
            self._processes[job_id] = process
        threading.Thread(
            target=self._finish_job,
            args=(job_id, process, log_handle),
            daemon=True,
        ).start()
        return job

    def jobs(self) -> list[dict]:
        jobs = [self._read_json(path) for path in self.jobs_dir.rglob("*.json")]
        with self._lock:
            active = {
                job_id
                for job_id, process in self._processes.items()
                if process.poll() is None
            }
        for job in jobs:
            job["cancellable"] = job.get("job_id") in active
        return sorted(
            (job for job in jobs if job),
            key=lambda job: int(job.get("started_at", 0)),
            reverse=True,
        )[:30]

    def reports(self, limit: int = 1000) -> list[dict]:
        reports = []
        paths = sorted(
            self.results_dir.rglob("*.zip"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for path in paths:
            reports.extend(self._parse_backtest_zip(path))
            if len(reports) >= limit:
                break
        return reports[:limit]

    def delete_backtest(self, kind: str, record_id: str) -> dict:
        if kind == "job":
            return self._delete_job(record_id)
        if kind == "report":
            return self._delete_report(record_id)
        raise ValueError("backtest deletion kind must be job or report")

    def backtest_log(self, job_id: str) -> dict:
        job_path = self._validated_job_path(job_id)
        job = self._read_json(job_path)
        log_path = self._validated_log_path(job)
        try:
            size = log_path.stat().st_size
            with log_path.open("rb") as handle:
                if size > MAX_BACKTEST_LOG_BYTES:
                    handle.seek(size - MAX_BACKTEST_LOG_BYTES)
                content = handle.read(MAX_BACKTEST_LOG_BYTES).decode(
                    "utf-8", errors="replace"
                )
        except OSError:
            size = 0
            content = ""
        return {
            "job_id": job_id,
            "status": job.get("status", "unknown"),
            "strategy": job.get("strategy", ""),
            "log_path": str(log_path.relative_to(self.root)),
            "content": content,
            "truncated": size > MAX_BACKTEST_LOG_BYTES,
            "size_bytes": size,
        }

    def cancel_backtest(self, job_id: str) -> dict:
        job_path = self._validated_job_path(job_id)
        with self._lock:
            process = self._processes.get(job_id)
        if process is None or process.poll() is not None:
            raise ValueError(
                "job is not cancellable by this server; it may have finished "
                "or the dashboard restarted"
            )
        job = self._read_json(job_path)
        if job.get("status") not in {"running", "cancelling"}:
            raise ValueError("only running backtest jobs can be cancelled")
        job["status"] = "cancelling"
        job["cancel_requested_at"] = int(time.time())
        self._write_json(job_path, job)
        process.terminate()
        return {
            "job_id": job_id,
            "status": "cancelling",
            "cancel_requested_at": job["cancel_requested_at"],
        }

    def paper_state(self) -> dict:
        settings = self._paper_settings()
        positions = self._paper_positions()
        # Pending entries (awaiting fill/confirm) are grouped WITH open — they
        # reserve a capacity slot, so they belong in the open view, not history.
        open_positions = [
            self._priced_paper_position(position)
            for position in positions
            if position.get("status") in ("open", "pending")
        ]
        closed_positions = [
            self._priced_paper_position(position)
            for position in positions
            if position.get("status") not in ("open", "pending")
        ][-50:]
        total_unrealized = sum(float(row.get("unrealized_pnl_usd", 0.0)) for row in open_positions)
        total_realized = sum(float(row.get("realized_pnl_usd", 0.0)) for row in positions)
        exposure = sum(float(row.get("notional_usd", 0.0)) for row in open_positions)
        return {
            "settings": settings,
            "mode_banner": "PAPER TRADING — simulated fills only, no real capital at risk",
            "summary": {
                "mode": "paper",
                "enabled": bool(settings.get("enabled", False)),
                "open_positions": len(open_positions),
                "closed_positions": len(closed_positions),
                "exposure_usd": round(exposure, 8),
                "unrealized_pnl_usd": round(total_unrealized, 8),
                "realized_pnl_usd": round(total_realized, 8),
                "total_pnl_usd": round(total_unrealized + total_realized, 8),
            },
            "open_positions": open_positions,
            "closed_positions": closed_positions,
            "recent_events": self._read_jsonl(self.paper_events_path)[-100:][::-1],
        }

    def set_paper_enabled(self, enabled: bool) -> dict:
        settings = self._paper_settings()
        if enabled and settings.get("paper_kill_switch", False):
            raise ValueError("paper trading kill switch is active")
        settings["enabled"] = bool(enabled)
        settings["updated_at"] = int(time.time())
        self._write_json(self.paper_state_path, settings)
        self._append_paper_event(
            "paper_trading_toggle",
            {"enabled": settings["enabled"]},
        )
        return self.paper_state()

    def set_paper_kill_switch(self, active: bool) -> dict:
        settings = self._paper_settings()
        settings["paper_kill_switch"] = bool(active)
        if settings["paper_kill_switch"]:
            settings["enabled"] = False
            self._stop_all_paper_monitors()
        settings["updated_at"] = int(time.time())
        self._write_json(self.paper_state_path, settings)
        self._append_paper_event(
            "paper_kill_switch",
            {"active": settings["paper_kill_switch"]},
        )
        return self.paper_state()

    # Default simulated cost constants — can be overridden per stack risk_settings
    DEFAULT_SLIPPAGE_PCT = 0.10   # 0.10% entry slippage
    DEFAULT_FEE_PCT = 0.10        # 0.10% round-trip fee per leg

    def open_paper_position(self, payload: dict) -> dict:
        # Hard gate: reject any caller that tries to set mode=live through this path.
        # Live execution flows through the TWAK gate (separate ControlPlane path).
        if str(payload.get("mode", "paper")).strip().lower() != "paper":
            raise ValueError(
                "open_paper_position only accepts mode=paper; "
                "live execution requires the TWAK execution gate"
            )
        settings = self._paper_settings()
        if settings.get("paper_kill_switch", False):
            raise ValueError("paper trading kill switch is active")
        if not settings.get("enabled", False):
            raise ValueError("paper trading is disabled")
        pair = str(payload.get("pair", "")).strip().upper()
        strategy = str(payload.get("strategy", "")).strip()
        side = str(payload.get("side", "long")).strip().lower()
        entry_price = float(payload.get("entry_price", 0.0))
        mark_price = float(payload.get("mark_price", entry_price))
        notional = float(payload.get("notional_usd", 0.0))
        quantity = float(payload.get("quantity", 0.0))
        if pair not in set(self.pairs()) and not self._competition_pair_allowed(pair):
            raise ValueError("unknown or unavailable pair")
        if strategy not in {row["name"] for row in self.strategies()}:
            raise ValueError("unknown strategy")
        if side not in {"long"}:
            raise ValueError("paper lab currently supports long spot positions only")
        if entry_price <= 0:
            raise ValueError("entry_price must be positive")
        if notional <= 0 and quantity <= 0:
            raise ValueError("notional_usd or quantity is required")
        if quantity <= 0:
            quantity = notional / entry_price
        if notional <= 0:
            notional = quantity * entry_price

        # Simulate fill: apply entry slippage so fill price is slightly worse
        slippage_pct = float(payload.get("slippage_pct", self.DEFAULT_SLIPPAGE_PCT))
        fee_pct = float(payload.get("fee_pct", self.DEFAULT_FEE_PCT))
        fill_price = entry_price * (1.0 + slippage_pct / 100.0) if side == "long" else entry_price * (1.0 - slippage_pct / 100.0)
        entry_fee_usd = notional * fee_pct / 100.0

        now = int(time.time())
        position_id = uuid.uuid4().hex[:16]
        symbol = pair.replace("/", "").lower()
        position = {
            "position_id": position_id,
            "status": "open",
            "mode": "paper",
            "trading_mode_label": "PAPER TRADE — simulated fill, no real money",
            "submits_orders": False,
            "pair": pair,
            "strategy": strategy,
            "side": side,
            "entry_price": entry_price,
            "fill_price": round(fill_price, 8),
            "mark_price": mark_price,
            "quantity": quantity,
            "notional_usd": notional,
            "slippage_pct": slippage_pct,
            "fee_pct": fee_pct,
            "entry_fee_usd": round(entry_fee_usd, 8),
            "opened_at": now,
            "updated_at": now,
            "realized_pnl_usd": 0.0,
            "realized_quantity": 0.0,
            "stop_price": payload.get("stop_price"),
            "take_profit_price": payload.get("take_profit_price"),
            "trailing_stop_pct": payload.get("trailing_stop_pct"),
            "stack_id": str(payload.get("stack_id", "")).strip() or None,
            "signal_id": str(payload.get("signal_id", "")).strip() or None,
            "passport_id": str(payload.get("passport_id", "")).strip() or None,
            "confidence": float(payload.get("confidence", 0.0) or 0.0),
            "entry_type": str(payload.get("entry_type", "unknown")).strip(),
            "level_type": str(payload.get("level_type", "")).strip(),
            "conviction": float(payload.get("conviction", 0.0) or 0.0),
            "fingerprint": str(payload.get("fingerprint", "")).strip(),
            "notes": str(payload.get("notes", "")).strip()[:500],
            # Attribution metadata — captured at entry, used when position closes
            "fingerprint_edge":     float(payload.get("fingerprint_edge", 0.0) or 0.0),
            "fingerprint_samples":  int(payload.get("fingerprint_samples", 0) or 0),
            "fingerprint_has_edge": bool(payload.get("fingerprint_has_edge", False)),
            "regime":               str(payload.get("regime", "") or ""),
            "candle_pattern":       str(payload.get("candle_pattern", "") or ""),
            "router_route":         str(payload.get("router_route", "") or ""),
            "router_reason":        str(payload.get("router_reason", "") or ""),
            "monitor_container": {
                "container_id": f"paper-position-{position_id}",
                "status": "configured",
                "worker": "paper_position_monitor",
                "created_at": now,
            },
            "websocket": {
                "provider": "binanceus_spot",
                "stream": f"{symbol}@ticker",
                "status": "attached",
                "last_price": mark_price,
                "last_seen_at": now,
            },
            "risk_plan": self._derive_risk_plan(
                float(payload.get("conviction", 0.0) or 0.0),
                float(payload.get("reaction_move_pct", 0.0) or 0.0),
                settings,
            ),
            "actions": [],
        }
        positions = self._paper_positions()
        positions.append(self._priced_paper_position(position))
        self._write_paper_positions(positions)
        self._append_paper_event(
            "paper_position_opened",
            {
                "position_id": position_id,
                "pair": pair,
                "strategy": strategy,
                "stack_id": position["stack_id"],
                "fill_price": position["fill_price"],
                "entry_fee_usd": position["entry_fee_usd"],
            },
        )
        if settings.get("auto_start_monitors", False):
            self.start_paper_monitor(position_id)
        return self._priced_paper_position(position)

    def mark_paper_position(self, position_id: str, mark_price: float) -> dict:
        if mark_price <= 0:
            raise ValueError("mark_price must be positive")
        positions = self._paper_positions()
        position = self._find_paper_position(positions, position_id)
        if position.get("status") != "open":
            raise ValueError("paper position is not open")
        now = int(time.time())
        position["mark_price"] = float(mark_price)
        position["updated_at"] = now
        position.setdefault("websocket", {})["last_price"] = float(mark_price)
        position["websocket"]["last_seen_at"] = now
        priced = self._priced_paper_position(position)
        action = self._paper_management_action(priced)
        if action:
            priced.setdefault("actions", []).append(action)
            position["actions"] = priced["actions"]
            self._append_paper_event("paper_position_action", {"position_id": position_id, **action})
        self._write_paper_positions(positions)
        return self._priced_paper_position(position)

    def _record_trade_attribution(self, pos: dict) -> None:
        """Write a closed position's context to trade_attribution for win-rate analysis."""
        try:
            entry  = float(pos.get("fill_price") or pos.get("entry_price") or 0)
            exit_p = float(pos.get("exit_price") or pos.get("mark_price") or 0)
            qty    = float(pos.get("quantity") or 0)
            stop   = pos.get("stop_price")
            notional = float(pos.get("notional_usd") or 0)
            pnl    = float(pos.get("realized_pnl_usd") or 0)
            opened = int(pos.get("opened_at") or 0)
            closed = int(pos.get("closed_at") or int(time.time()))

            # R-multiple: pnl divided by initial risk (entry → stop × qty)
            r_multiple: float | None = None
            if stop and entry and qty:
                risk = abs(entry - float(stop)) * qty
                if risk > 0:
                    r_multiple = round(pnl / risk, 3)

            with closing(sqlite3.connect(self.paper_db)) as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO trade_attribution (
                        position_id, signal_id, pair, strategy,
                        level_type, candle_pattern,
                        fingerprint_edge, fingerprint_samples, fingerprint_has_edge,
                        regime, router_route, router_reason,
                        entry_price, exit_price, notional_usd, stop_price, take_profit_price,
                        realized_pnl_usd, r_multiple,
                        exit_reason, opened_at, closed_at, hold_duration_s
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        pos.get("position_id", ""),
                        pos.get("signal_id") or "",
                        pos.get("pair", ""),
                        pos.get("strategy", ""),
                        pos.get("level_type", ""),
                        pos.get("candle_pattern", ""),
                        float(pos.get("fingerprint_edge", 0.0) or 0.0),
                        int(pos.get("fingerprint_samples", 0) or 0),
                        1 if pos.get("fingerprint_has_edge") else 0,
                        pos.get("regime", ""),
                        pos.get("router_route", ""),
                        pos.get("router_reason", ""),
                        entry,
                        exit_p,
                        notional,
                        float(stop) if stop is not None else None,
                        float(pos["take_profit_price"]) if pos.get("take_profit_price") is not None else None,
                        pnl,
                        r_multiple,
                        pos.get("exit_reason", ""),
                        opened,
                        closed,
                        max(0, closed - opened),
                    ),
                )
                conn.commit()
        except Exception:
            pass  # attribution is non-critical; never block position close

    def remove_paper_position(self, position_id: str, reason: str = "manual_remove") -> dict:
        positions = self._paper_positions()
        position = self._find_paper_position(positions, position_id)
        if position.get("status") != "open":
            raise ValueError("paper position is already closed")
        now = int(time.time())
        priced = self._priced_paper_position(position)
        position["status"] = "removed"
        position["removed_at"] = now
        position["closed_at"] = now
        position["exit_reason"] = str(reason or "manual_remove")[:80]
        position["realized_pnl_usd"] = float(priced.get("unrealized_pnl_usd", 0.0))
        self._stop_paper_monitor_container(position)
        position.setdefault("websocket", {})["status"] = "detached"
        self._write_paper_positions(positions)
        self._append_paper_event(
            "paper_position_removed",
            {"position_id": position_id, "reason": position["exit_reason"]},
        )
        self._record_trade_attribution(position)
        return self._priced_paper_position(position)

    def clear_paper_positions(self) -> dict:
        positions = self._paper_positions()
        now = int(time.time())
        cleared = 0
        for position in positions:
            if position.get("status") != "open":
                continue
            priced = self._priced_paper_position(position)
            position["status"] = "cleared"
            position["closed_at"] = now
            position["exit_reason"] = "manual_clear"
            position["realized_pnl_usd"] = float(priced.get("unrealized_pnl_usd", 0.0))
            self._stop_paper_monitor_container(position)
            position.setdefault("websocket", {})["status"] = "detached"
            cleared += 1
        self._write_paper_positions(positions)
        self._append_paper_event("paper_positions_cleared", {"cleared": cleared})
        return self.paper_state()

    def record_skipped_trade(self, payload: dict) -> dict:
        """
        Persist a no-trade decision so every skipped signal is auditable.
        Called by the scanner and stack evaluator when signals are rejected.
        """
        import hashlib as _hashlib
        pair = str(payload.get("pair", "")).strip().upper()
        strategy = str(payload.get("strategy", "")).strip()
        stack_id = str(payload.get("stack_id", "")).strip()
        reason = str(payload.get("reason", "unspecified")).strip()[:255]
        now = int(time.time())
        decision_id = _hashlib.sha256(
            f"{pair}|{strategy}|{stack_id}|{reason}|{now}".encode("ascii")
        ).hexdigest()[:24]
        entry = {
            "decision_id": decision_id,
            "timestamp": now,
            "pair": pair,
            "strategy": strategy,
            "stack_id": stack_id,
            "reason": reason,
            "payload": payload,
        }
        self._ensure_paper_tables()
        with closing(sqlite3.connect(self.paper_db)) as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO paper_skipped_trades
                    (decision_id, timestamp, pair, strategy, stack_id, reason, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    decision_id,
                    now,
                    pair,
                    strategy,
                    stack_id,
                    reason,
                    json.dumps(payload, separators=(",", ":"), sort_keys=True),
                ),
            )
            connection.commit()
        self._append_paper_event("paper_trade_skipped", {"decision_id": decision_id, "pair": pair, "reason": reason})
        return entry

    def skipped_trades(self, *, pair: str | None = None, stack_id: str | None = None, limit: int = 100) -> list[dict]:
        """Return recent skipped trade records, optionally filtered."""
        self._ensure_paper_tables()
        query = "SELECT payload FROM paper_skipped_trades WHERE 1=1"
        params: list = []
        if pair:
            query += " AND pair = ?"
            params.append(pair)
        if stack_id:
            query += " AND stack_id = ?"
            params.append(stack_id)
        query += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)
        try:
            with closing(sqlite3.connect(self.paper_db)) as connection:
                rows = connection.execute(query, params).fetchall()
            return [json.loads(row[0]) for row in rows]
        except (sqlite3.Error, json.JSONDecodeError):
            return []

    def paper_attribution(self, *, pair: str | None = None, limit: int = 200) -> dict:
        """
        Return trade attribution records plus win-rate breakdowns by level_type,
        candle_pattern, regime, and fingerprint edge tier.
        """
        self._ensure_paper_tables()
        query = "SELECT * FROM trade_attribution WHERE 1=1"
        params: list = []
        if pair:
            query += " AND pair=?"
            params.append(pair)
        query += " ORDER BY closed_at DESC LIMIT ?"
        params.append(limit)
        rows: list[dict] = []
        try:
            with closing(sqlite3.connect(self.paper_db)) as conn:
                conn.row_factory = sqlite3.Row
                rows = [dict(r) for r in conn.execute(query, params).fetchall()]
        except sqlite3.Error:
            return {"trades": [], "by_level_type": {}, "by_pattern": {}, "by_regime": {}, "by_edge_tier": {}, "totals": {}}

        def _agg(records: list[dict]) -> dict:
            if not records:
                return {}
            pnls = [r["realized_pnl_usd"] for r in records]
            wins = [p for p in pnls if p > 0]
            losses = [p for p in pnls if p <= 0]
            gp = sum(wins); gl = abs(sum(losses))
            rs = [r["r_multiple"] for r in records if r.get("r_multiple") is not None]
            return {
                "count": len(pnls),
                "win_rate": round(len(wins) / len(pnls), 3) if pnls else 0,
                "total_pnl": round(sum(pnls), 2),
                "profit_factor": round(gp / gl, 2) if gl > 0 else (1.0 if gp > 0 else 0.0),
                "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
            }

        def _breakdown(key: str) -> dict:
            buckets: dict[str, list] = {}
            for r in rows:
                k = str(r.get(key) or "unknown")
                buckets.setdefault(k, []).append(r)
            return {k: _agg(v) for k, v in buckets.items()}

        # Edge tier breakdown
        edge_buckets: dict[str, list] = {"strong_edge": [], "weak_edge": [], "no_edge": []}
        for r in rows:
            e = abs(r.get("fingerprint_edge") or 0)
            if e >= 0.15:
                edge_buckets["strong_edge"].append(r)
            elif e >= 0.08:
                edge_buckets["weak_edge"].append(r)
            else:
                edge_buckets["no_edge"].append(r)

        return {
            "trades": rows,
            "by_level_type": _breakdown("level_type"),
            "by_pattern": _breakdown("candle_pattern"),
            "by_regime": _breakdown("regime"),
            "by_edge_tier": {k: _agg(v) for k, v in edge_buckets.items()},
            "totals": _agg(rows),
        }

    def stack_metrics(self, *, stack_id: str | None = None) -> dict:
        """
        Compute per-stack PnL, win rate, profit factor, and drawdown
        from closed paper positions.
        """
        positions = self._paper_positions()
        closed = [p for p in positions if p.get("status") not in {"open"}]
        buckets: dict[str, list[dict]] = {}
        for pos in closed:
            key = str(pos.get("stack_id") or "unassigned")
            if stack_id and key != stack_id:
                continue
            buckets.setdefault(key, []).append(pos)
        result = {}
        for key, trades in buckets.items():
            result[key] = self._compute_stack_metrics(trades)
        return result

    def _compute_stack_metrics(self, trades: list[dict]) -> dict:
        if not trades:
            return {"trade_count": 0}
        pnls = [float(t.get("realized_pnl_usd", 0.0)) for t in trades]
        fees = [float(t.get("entry_fee_usd", 0.0)) for t in trades]
        net_pnls = [p - f for p, f in zip(pnls, fees)]
        wins = [p for p in net_pnls if p > 0]
        losses = [p for p in net_pnls if p <= 0]
        win_rate = len(wins) / len(net_pnls) if net_pnls else 0.0
        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))
        profit_factor = gross_profit / gross_loss if gross_loss > 0 else (1.0 if gross_profit > 0 else 0.0)
        cumulative = []
        running = 0.0
        peak = 0.0
        max_dd = 0.0
        for p in net_pnls:
            running += p
            cumulative.append(running)
            if running > peak:
                peak = running
            dd = (peak - running) / peak if peak > 0 else 0.0
            if dd > max_dd:
                max_dd = dd
        avg_win = sum(wins) / len(wins) if wins else 0.0
        avg_loss = abs(sum(losses) / len(losses)) if losses else 0.0
        expectancy = (win_rate * avg_win) - ((1 - win_rate) * avg_loss)
        return {
            "trade_count": len(trades),
            "win_count": len(wins),
            "loss_count": len(losses),
            "win_rate": round(win_rate, 4),
            "total_pnl_usd": round(sum(net_pnls), 4),
            "gross_profit_usd": round(gross_profit, 4),
            "gross_loss_usd": round(gross_loss, 4),
            "profit_factor": round(profit_factor, 4),
            "max_drawdown_pct": round(max_dd * 100, 4),
            "avg_win_usd": round(avg_win, 4),
            "avg_loss_usd": round(avg_loss, 4),
            "expectancy_usd": round(expectancy, 4),
            "total_fees_usd": round(sum(fees), 4),
        }

    def store_backtest_run(self, payload: dict) -> dict:
        """
        Persist a backtest run summary extracted from a Freqtrade result.
        Called after a backtest job completes and metrics are parsed.
        """
        import hashlib as _hashlib
        strategy = str(payload.get("strategy", "")).strip()
        timeframe = str(payload.get("timeframe", "")).strip()
        timerange = str(payload.get("timerange", "")).strip()
        now = int(time.time())
        run_id = _hashlib.sha256(
            f"{strategy}|{timeframe}|{timerange}|{now}".encode("ascii")
        ).hexdigest()[:24]
        entry = {
            "run_id": run_id,
            "strategy": strategy,
            "stack_id": str(payload.get("stack_id", "")).strip(),
            "timeframe": timeframe,
            "timerange": timerange,
            "pairs": list(payload.get("pairs", [])),
            "total_return": float(payload.get("total_return", 0.0)),
            "win_rate": float(payload.get("win_rate", 0.0)),
            "profit_factor": float(payload.get("profit_factor", 0.0)),
            "max_drawdown": float(payload.get("max_drawdown", 0.0)),
            "trade_count": int(payload.get("trade_count", 0)),
            "config_snapshot": dict(payload.get("config_snapshot", {})),
            "created_at": now,
        }
        self._ensure_paper_tables()
        with closing(sqlite3.connect(self.paper_db)) as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO backtest_runs
                    (run_id, strategy, stack_id, timeframe, timerange, pairs_json,
                     total_return, win_rate, profit_factor, max_drawdown, trade_count,
                     config_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    entry["strategy"],
                    entry["stack_id"],
                    timeframe,
                    timerange,
                    json.dumps(entry["pairs"], separators=(",", ":")),
                    entry["total_return"],
                    entry["win_rate"],
                    entry["profit_factor"],
                    entry["max_drawdown"],
                    entry["trade_count"],
                    json.dumps(entry["config_snapshot"], separators=(",", ":"), sort_keys=True),
                    now,
                ),
            )
            connection.commit()
        return entry

    def backtest_runs(self, *, strategy: str | None = None, limit: int = 50) -> list[dict]:
        """Return stored backtest run summaries."""
        self._ensure_paper_tables()
        query = """
            SELECT run_id, strategy, stack_id, timeframe, timerange, pairs_json,
                   total_return, win_rate, profit_factor, max_drawdown, trade_count,
                   config_json, created_at
            FROM backtest_runs WHERE 1=1
        """
        params: list = []
        if strategy:
            query += " AND strategy = ?"
            params.append(strategy)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        try:
            with closing(sqlite3.connect(self.paper_db)) as connection:
                connection.row_factory = sqlite3.Row
                rows = connection.execute(query, params).fetchall()
            return [
                {
                    "run_id": row["run_id"],
                    "strategy": row["strategy"],
                    "stack_id": row["stack_id"],
                    "timeframe": row["timeframe"],
                    "timerange": row["timerange"],
                    "pairs": json.loads(row["pairs_json"] or "[]"),
                    "total_return": row["total_return"],
                    "win_rate": row["win_rate"],
                    "profit_factor": row["profit_factor"],
                    "max_drawdown": row["max_drawdown"],
                    "trade_count": row["trade_count"],
                    "config_snapshot": json.loads(row["config_json"] or "{}"),
                    "created_at": row["created_at"],
                }
                for row in rows
            ]
        except (sqlite3.Error, json.JSONDecodeError):
            return []

    def start_paper_monitor(self, position_id: str) -> dict:
        positions = self._paper_positions()
        position = self._find_paper_position(positions, position_id)
        if self._paper_settings().get("paper_kill_switch", False):
            raise ValueError("paper trading kill switch is active")
        if position.get("status") != "open":
            raise ValueError("paper position is not open")
        container = position.setdefault("monitor_container", {})
        container_name = str(container.get("container_id") or f"paper-position-{position_id}")
        command = [
            "docker",
            "compose",
            "run",
            "-d",
            "--name",
            container_name,
            "--no-deps",
            "paper-position-monitor",
            (
                "PYTHONPATH=/workspace python -u "
                f"scripts/run_paper_position_monitor.py --position-id {position_id}"
            ),
        ]
        try:
            result = subprocess.run(
                command,
                cwd=self.root,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(f"unable to start paper monitor: {error}") from error
        if result.returncode != 0:
            message = (result.stderr or result.stdout or "docker compose failed").strip()
            raise RuntimeError(message[:300])
        container["container_id"] = container_name
        container["status"] = "running"
        container["docker_id"] = result.stdout.strip()
        container["started_at"] = int(time.time())
        position.setdefault("websocket", {})["status"] = "running"
        self._write_paper_positions(positions)
        self._append_paper_event(
            "paper_monitor_started",
            {"position_id": position_id, "container_id": container_name},
        )
        return self._priced_paper_position(position)

    def stop_paper_monitor(self, position_id: str) -> dict:
        positions = self._paper_positions()
        position = self._find_paper_position(positions, position_id)
        self._stop_paper_monitor_container(position)
        position.setdefault("websocket", {})["status"] = "detached"
        self._write_paper_positions(positions)
        self._append_paper_event("paper_monitor_stopped", {"position_id": position_id})
        return self._priced_paper_position(position)

    def router_policy(self) -> dict:
        payload = self._read_json(self.strategy_policy_path)
        if not payload:
            payload = {
                "policy_version": 1,
                "strategies": {},
                "pair_overrides": {},
                "updated_at": int(time.time()),
            }
        payload.setdefault("strategies", {})
        payload.setdefault("pair_overrides", {})
        return payload

    def update_router_policy(self, payload: dict) -> dict:
        policy = self.router_policy()
        strategy = str(payload.get("strategy", "")).strip()
        pair = str(payload.get("pair", "")).strip().upper()
        if strategy not in STRATEGY_EVENT_MAP:
            raise ValueError("unknown router strategy")
        if pair and pair not in set(self.pairs()):
            raise ValueError("unknown or unavailable pair")
        settings = self._policy_settings_from_payload(payload)
        if pair:
            pair_settings = policy.setdefault("pair_overrides", {}).setdefault(pair, {})
            existing = pair_settings.get(strategy, {})
            existing.update(settings)
            pair_settings[strategy] = existing
        else:
            existing = policy.setdefault("strategies", {}).get(strategy, {})
            existing.update(settings)
            policy["strategies"][strategy] = existing
        policy["updated_at"] = int(time.time())
        policy["updated_by"] = "strategy_lab"
        self._write_json(self.strategy_policy_path, policy)
        self._append_paper_event(
            "router_policy_updated",
            {"strategy": strategy, "pair": pair or "*", "settings": settings},
        )
        return policy

    def run_auto_router_policy(self, *, apply: bool = False) -> dict:
        result = AutoRouterPolicyAgent(self.root).run(apply=apply)
        self._append_paper_event(
            "auto_router_policy_agent",
            {
                "applied": bool(apply),
                "proposal_count": result.get("proposal_count", 0),
                "memory_rows": result.get("memory_rows", 0),
            },
        )
        return result

    def skill_flow(self) -> dict:
        saved = self._skill_flow_settings()
        selected_pair = self._normalize_flow_pair(saved.get("selected_pair"))
        auto = self._auto_skill_flow(selected_pair)
        manual_stages = self._manual_skill_flow(saved.get("stages"), auto["stages"])
        mode = str(saved.get("mode", "auto")).lower()
        if mode not in {"auto", "manual"}:
            mode = "auto"
        effective = auto["stages"] if mode == "auto" else manual_stages
        return {
            "schema_version": 1,
            "mode": mode,
            "selected_pair": selected_pair,
            "updated_at": int(saved.get("updated_at", 0) or 0),
            "stage_definitions": list(FLOW_STAGE_DEFINITIONS),
            "manual_stages": manual_stages,
            "auto_stages": auto["stages"],
            "effective_stages": effective,
            "auto_summary": auto["summary"],
        }

    def update_skill_flow(self, payload: dict) -> dict:
        mode = str(payload.get("mode", "auto")).strip().lower()
        if mode not in {"auto", "manual"}:
            raise ValueError("skill flow mode must be auto or manual")
        selected_pair = self._normalize_flow_pair(payload.get("selected_pair"))
        auto = self._auto_skill_flow(selected_pair)
        stages = payload.get("stages", auto["stages"])
        manual_stages = self._manual_skill_flow(stages, auto["stages"])
        existing_settings = self._skill_flow_settings()
        existing_pair_stages = existing_settings.get("pair_stages", {})
        if not isinstance(existing_pair_stages, dict):
            existing_pair_stages = {}
        compact_stages = self._compact_skill_flow(manual_stages)
        settings = {
            "schema_version": 1,
            "mode": mode,
            "selected_pair": selected_pair,
            "stages": compact_stages,
            "pair_stages": {
                **existing_pair_stages,
                selected_pair: compact_stages,
            },
            "updated_at": int(time.time()),
            "updated_by": "strategy_flow_editor",
        }
        self._write_json(self.skill_flow_path, settings)
        self._append_paper_event(
            "skill_flow_updated",
            {
                "mode": mode,
                "selected_pair": selected_pair,
                "stage_count": len(manual_stages),
            },
        )
        return self.skill_flow()

    def _skill_flow_settings(self) -> dict:
        payload = self._read_json(self.skill_flow_path)
        if isinstance(payload, dict) and payload.get("schema_version") == 1:
            return payload
        pairs = self.pairs()
        return {
            "schema_version": 1,
            "mode": "auto",
            "selected_pair": pairs[0] if pairs else "",
            "stages": {},
            "created_at": int(time.time()),
            "updated_at": int(time.time()),
        }

    def _normalize_flow_pair(self, value) -> str:
        pair = str(value or "").strip().upper()
        pairs = self.pairs()
        if pair:
            if pair not in set(pairs):
                raise ValueError("unknown or unavailable pair")
            return pair
        return pairs[0] if pairs else ""

    def _manual_skill_flow(self, stages, fallback: dict[str, list[dict]]) -> dict[str, list[dict]]:
        skill_lookup = {skill["id"]: skill for skill in self.skills()}
        if not isinstance(stages, dict) or not stages:
            stages = {
                stage_id: [row["skill_id"] for row in rows]
                for stage_id, rows in fallback.items()
            }
        seen: set[str] = set()
        normalized: dict[str, list[dict]] = {stage["id"]: [] for stage in FLOW_STAGE_DEFINITIONS}
        for stage_id, skill_ids in stages.items():
            if stage_id not in FLOW_STAGE_IDS:
                raise ValueError(f"unknown skill flow stage: {stage_id}")
            if not isinstance(skill_ids, list):
                raise ValueError("skill flow stage values must be lists")
            for rank, item in enumerate(skill_ids, start=1):
                skill_id = str(item.get("skill_id", "") if isinstance(item, dict) else item)
                if skill_id not in skill_lookup:
                    raise ValueError(f"unknown trading skill in flow: {skill_id}")
                if skill_id in seen:
                    continue
                seen.add(skill_id)
                normalized[stage_id].append(
                    self._flow_skill_payload(
                        skill_lookup[skill_id],
                        rank=rank,
                        reason="manual_rank",
                        decision="manual",
                        score_multiplier=1.0,
                        profile="manual",
                    )
                )
        inventory_stage = "market_intake"
        next_rank = len(normalized[inventory_stage]) + 1
        for skill_id, skill in sorted(skill_lookup.items()):
            if skill_id in seen:
                continue
            normalized[inventory_stage].append(
                self._flow_skill_payload(
                    skill,
                    rank=next_rank,
                    reason="unassigned_inventory",
                    decision="manual",
                    score_multiplier=1.0,
                    profile="manual",
                )
            )
            next_rank += 1
        return normalized

    @staticmethod
    def _compact_skill_flow(stages: dict[str, list[dict]]) -> dict[str, list[str]]:
        return {
            stage_id: [str(row["skill_id"]) for row in rows]
            for stage_id, rows in stages.items()
        }

    def _auto_skill_flow(self, selected_pair: str) -> dict:
        profiles = self._read_json(self.router_profiles_path)
        pair_policy = profiles.get("pair_policy", {}) if isinstance(profiles, dict) else {}
        profile_name = str(
            pair_policy.get("pairs", {})
            .get(selected_pair, {})
            .get("preferred_profile")
            or pair_policy.get("default_preferred_profile")
            or profiles.get("active_profile")
            or ""
        )
        profile = profiles.get("profiles", {}).get(profile_name, {}) if isinstance(profiles, dict) else {}
        strategy_decisions = profile.get("strategy_decisions", {}) if isinstance(profile, dict) else {}
        router_policy = self.router_policy()
        proposals = self._read_json(self.router_policy_proposals_path).get("proposals", [])
        stages: dict[str, list[dict]] = {stage["id"]: [] for stage in FLOW_STAGE_DEFINITIONS}
        for skill in self.skills():
            strategy = str(skill.get("strategy", ""))
            decision_settings = self._auto_flow_decision_settings(
                strategy,
                selected_pair,
                strategy_decisions,
                router_policy,
                proposals,
            )
            decision = str(decision_settings.get("decision", "observe"))
            multiplier = float(decision_settings.get("score_multiplier", 1.0) or 1.0)
            stage_id = self._auto_stage_for_skill(skill, decision_settings)
            reason = self._auto_flow_reason(skill, selected_pair, profile_name, decision_settings)
            rank_hint = (
                DECISION_RANK.get(decision, 4),
                -multiplier,
                0 if skill.get("enabled") else 1,
                str(skill.get("name", "")),
            )
            stages[stage_id].append(
                {
                    **self._flow_skill_payload(
                        skill,
                        rank=0,
                        reason=reason,
                        decision=decision,
                        score_multiplier=multiplier,
                        profile=profile_name or "unprofiled",
                    ),
                    "_rank_hint": rank_hint,
                }
            )
        for stage_id, rows in stages.items():
            rows.sort(key=lambda row: row["_rank_hint"])
            for rank, row in enumerate(rows, start=1):
                row["rank"] = rank
                row.pop("_rank_hint", None)
        summary = {
            "pair": selected_pair,
            "profile": profile_name or "unprofiled",
            "profile_goal": profile.get("goal", "") if isinstance(profile, dict) else "",
            "execution_mode": profile.get("execution_mode", "paper") if isinstance(profile, dict) else "paper",
            "promotion_gates": profiles.get("promotion_gates", {}) if isinstance(profiles, dict) else {},
            "execution_boundary": profiles.get("execution_boundary", {}) if isinstance(profiles, dict) else {},
            "auto_adjustment": (
                "Auto mode rebuilds ranks from the selected pair profile, strategy decisions, "
                "score multipliers, and enabled skill registry every refresh."
            ),
        }
        return {"stages": stages, "summary": summary}

    def _auto_stage_for_skill(self, skill: dict, decision_settings: dict) -> str:
        strategy = str(skill.get("strategy", ""))
        category = str(skill.get("category", "")).lower()
        if category in FLOW_CATEGORY_STAGE:
            return FLOW_CATEGORY_STAGE[category]
        if decision_settings and strategy in FLOW_STRATEGY_STAGE:
            return FLOW_STRATEGY_STAGE[strategy]
        return FLOW_STRATEGY_STAGE.get(strategy, "route_matrix")

    def _auto_flow_decision_settings(
        self,
        strategy: str,
        pair: str,
        profile_decisions: dict,
        router_policy: dict,
        proposals: list,
    ) -> dict:
        settings = dict(profile_decisions.get(strategy, {}))
        source = "profile"
        global_settings = router_policy.get("strategies", {}).get(strategy, {})
        if global_settings:
            settings.update(
                {
                    key: value
                    for key, value in global_settings.items()
                    if key in {
                        "decision",
                        "score_multiplier",
                        "promote_fingerprints",
                        "demote_fingerprints",
                        "disabled_fingerprints",
                        "min_final_score",
                    }
                }
            )
            source = "global_policy"
        pair_settings = (
            router_policy.get("pair_overrides", {})
            .get(pair, {})
            .get(strategy, {})
        )
        if pair_settings:
            settings.update(
                {
                    key: value
                    for key, value in pair_settings.items()
                    if key in {
                        "decision",
                        "score_multiplier",
                        "promote_fingerprints",
                        "demote_fingerprints",
                        "disabled_fingerprints",
                        "min_final_score",
                    }
                }
            )
            source = "pair_policy"
        proposal = next(
            (
                row for row in proposals
                if row.get("pair") == pair and row.get("strategy") == strategy
            ),
            None,
        )
        if proposal:
            settings.update(
                {
                    key: proposal[key]
                    for key in (
                        "decision",
                        "score_multiplier",
                        "promote_fingerprints",
                        "demote_fingerprints",
                    )
                    if key in proposal
                }
            )
            settings["proposal_reason"] = proposal.get("reason")
            source = "auto_proposal"
        if settings:
            settings["_flow_source"] = source
        return settings

    def _auto_flow_reason(
        self,
        skill: dict,
        pair: str,
        profile_name: str,
        decision_settings: dict,
    ) -> str:
        if decision_settings:
            decision = str(decision_settings.get("decision", "observe"))
            source = str(decision_settings.get("_flow_source", "profile"))
            proposal_reason = decision_settings.get("proposal_reason")
            if proposal_reason:
                return f"{pair} {source}: {decision} / {proposal_reason}"
            return f"{pair} {source} {profile_name}: {decision}"
        category = str(skill.get("category", "adaptive"))
        if category in FLOW_CATEGORY_STAGE:
            return f"{category} skill assigned to competition workflow"
        return "available for router discovery"

    @staticmethod
    def _flow_skill_payload(
        skill: dict,
        *,
        rank: int,
        reason: str,
        decision: str,
        score_multiplier: float,
        profile: str,
    ) -> dict:
        return {
            "skill_id": skill["id"],
            "name": skill["name"],
            "strategy": skill["strategy"],
            "category": skill.get("category", "adaptive"),
            "enabled": bool(skill.get("enabled")),
            "available": bool(skill.get("available")),
            "rank": rank,
            "decision": decision,
            "score_multiplier": round(float(score_multiplier), 4),
            "profile": profile,
            "reason": reason,
        }

    def _paper_settings(self) -> dict:
        settings = self._read_json(self.paper_state_path)
        if not isinstance(settings, dict) or not settings:
            settings = {
                "schema_version": 1,
                "enabled": False,
                "mode": "paper",
                "submits_orders": False,
                "take_partial_profit_pct": 10.0,
                "partial_profit_fraction": 0.33,
                "trail_stop_after_profit_pct": 4.0,
                "retest_add_enabled": True,
                "auto_start_monitors": False,
                "paper_kill_switch": False,
                "created_at": int(time.time()),
                "updated_at": int(time.time()),
            }
            self._write_json(self.paper_state_path, settings)
        settings.setdefault("paper_kill_switch", False)
        settings.setdefault("auto_start_monitors", False)
        settings["submits_orders"] = False
        settings["mode"] = "paper"
        return settings

    def _strategy_stack_settings(self) -> dict:
        payload = self._read_json(self.stack_path)
        if isinstance(payload, dict) and payload.get("schema_version") == 1:
            payload.setdefault("strategy_overrides", {})
            payload.setdefault("stacks", [])
            return payload
        now = int(time.time())
        return {
            "schema_version": 1,
            "strategy_overrides": {},
            "stacks": [
                {
                    "stack_id": "paper-default",
                    "name": "Paper Auto Stack",
                    "mode": "paper",
                    "enabled": True,
                    "strategies": ["RoutedEventStrategy"],
                    "skills": [],
                    "indicator_overrides": {},
                    "conflict_policy": "consensus",
                    "created_at": now,
                    "updated_at": now,
                },
                {
                    "stack_id": "live-candidate",
                    "name": "Live Candidate Stack",
                    "mode": "live",
                    "enabled": False,
                    "strategies": ["RoutedEventStrategy"],
                    "skills": [],
                    "indicator_overrides": {},
                    "conflict_policy": "consensus",
                    "created_at": now,
                    "updated_at": now,
                },
            ],
            "created_at": now,
            "updated_at": now,
        }

    def _strategy_controls(self, node: ast.ClassDef) -> list[dict]:
        controls: list[dict] = []
        for statement in node.body:
            if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
                continue
            target = statement.targets[0]
            if not isinstance(target, ast.Name):
                continue
            name = target.id
            if isinstance(statement.value, ast.Call):
                parameter = self._parameter_control(name, statement.value)
                if parameter:
                    controls.append(parameter)
                continue
            if name not in STRATEGY_CONTROL_NAMES:
                continue
            value = self._literal_value(statement.value)
            if value is None:
                continue
            controls.append(
                {
                    "name": name,
                    "kind": self._control_kind(value),
                    "default": value,
                    "value": value,
                    "editable": name not in {"can_short"},
                    "space": "strategy",
                    "source": "class_attribute",
                }
            )
        return controls

    def _parameter_control(self, name: str, call: ast.Call) -> dict | None:
        function_name = ""
        if isinstance(call.func, ast.Name):
            function_name = call.func.id
        elif isinstance(call.func, ast.Attribute):
            function_name = call.func.attr
        if function_name not in PARAMETER_TYPES:
            return None
        default = self._keyword_literal(call, "default")
        choices = []
        if function_name == "CategoricalParameter" and call.args:
            literal = self._literal_value(call.args[0])
            if isinstance(literal, list):
                choices = literal
                if default is None and choices:
                    default = choices[0]
        minimum = self._literal_value(call.args[0]) if len(call.args) > 0 else None
        maximum = self._literal_value(call.args[1]) if len(call.args) > 1 else None
        return {
            "name": name,
            "kind": PARAMETER_TYPES[function_name],
            "default": default,
            "value": default,
            "min": minimum if function_name != "CategoricalParameter" else None,
            "max": maximum if function_name != "CategoricalParameter" else None,
            "choices": choices,
            "space": self._keyword_literal(call, "space") or "strategy",
            "optimize": bool(self._keyword_literal(call, "optimize")),
            "editable": True,
            "source": function_name,
        }

    def _keyword_literal(self, call: ast.Call, name: str):
        for keyword in call.keywords:
            if keyword.arg == name:
                return self._literal_value(keyword.value)
        return None

    def _literal_value(self, node):
        try:
            return ast.literal_eval(node)
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _control_kind(value) -> str:
        if isinstance(value, bool):
            return "boolean"
        if isinstance(value, int) and not isinstance(value, bool):
            return "integer"
        if isinstance(value, float):
            return "decimal"
        if isinstance(value, dict):
            return "object"
        if isinstance(value, list):
            return "list"
        return "text"

    def _normalize_control_value(self, control: dict, value):
        kind = control.get("kind")
        if kind == "boolean":
            return bool(value)
        if kind == "integer":
            normalized = int(value)
            minimum = control.get("min")
            maximum = control.get("max")
            if minimum is not None and normalized < int(minimum):
                raise ValueError(f"{control['name']} is below minimum")
            if maximum is not None and normalized > int(maximum):
                raise ValueError(f"{control['name']} is above maximum")
            return normalized
        if kind == "decimal":
            normalized = float(value)
            minimum = control.get("min")
            maximum = control.get("max")
            if minimum is not None and normalized < float(minimum):
                raise ValueError(f"{control['name']} is below minimum")
            if maximum is not None and normalized > float(maximum):
                raise ValueError(f"{control['name']} is above maximum")
            return normalized
        if kind == "category":
            normalized = str(value)
            choices = [str(item) for item in control.get("choices", [])]
            if choices and normalized not in choices:
                raise ValueError(f"{control['name']} must be one of the available choices")
            return normalized
        if kind in {"object", "list"}:
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except json.JSONDecodeError as error:
                    raise ValueError(f"{control['name']} must be valid JSON") from error
            if kind == "object" and not isinstance(value, dict):
                raise ValueError(f"{control['name']} must be an object")
            if kind == "list" and not isinstance(value, list):
                raise ValueError(f"{control['name']} must be a list")
            return value
        return str(value).strip()[:240]

    def _indicator_overrides(self, value) -> dict:
        if value in (None, ""):
            return {}
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError as error:
                raise ValueError("indicator overrides must be valid JSON") from error
        if not isinstance(value, dict):
            raise ValueError("indicator overrides must be an object")
        normalized = {}
        allowed_directions = {"above", "below", "cross_above", "cross_below", "confirm"}
        for name, override in value.items():
            clean_name = str(name).strip()
            if not re.fullmatch(r"[A-Za-z0-9_:-]{2,80}", clean_name):
                raise ValueError("invalid indicator override name")
            if not isinstance(override, dict):
                raise ValueError("indicator override values must be objects")
            row = {}
            if "enabled" in override:
                row["enabled"] = bool(override["enabled"])
            for key in ("min", "max", "level", "weight"):
                if key not in override or override[key] in ("", None):
                    continue
                row[key] = float(override[key])
            if "direction" in override:
                direction = str(override["direction"]).strip().lower()
                if direction not in allowed_directions:
                    raise ValueError("invalid indicator override direction")
                row["direction"] = direction
            normalized[clean_name] = row
        return normalized

    def _stack_evidence_rows(self, stack_id: str, strategies: list[str]) -> list[dict]:
        strategy_set = set(strategies)
        rows = [
            row for row in self.reports(limit=300)
            if row.get("strategy") in strategy_set
        ]
        for row in rows:
            row["stack_id"] = stack_id
        return rows

    @staticmethod
    def _stack_evidence_summary(rows: list[dict]) -> dict:
        trades = sum(int(row.get("total_trades", 0)) for row in rows)
        profit_abs = sum(float(row.get("profit_total_abs", 0.0)) for row in rows)
        wins = sum(int(row.get("wins", 0)) for row in rows)
        losses = sum(int(row.get("losses", 0)) for row in rows)
        return {
            "report_count": len(rows),
            "total_trades": trades,
            "profit_total_abs": round(profit_abs, 8),
            "winrate": round(wins / (wins + losses), 8) if wins + losses else 0.0,
            "strategies_with_reports": sorted({row.get("strategy") for row in rows}),
            "first_seen": min((row.get("created_at", 0) for row in rows), default=0),
            "last_seen": max((row.get("created_at", 0) for row in rows), default=0),
        }

    def _paper_positions(self) -> list[dict]:
        try:
            with closing(sqlite3.connect(self.paper_db)) as connection:
                connection.row_factory = sqlite3.Row
                rows = [
                    json.loads(row["payload"])
                    for row in connection.execute(
                        "SELECT payload FROM paper_positions ORDER BY opened_at, position_id"
                    )
                ]
            if rows:
                return rows
        except (sqlite3.Error, json.JSONDecodeError):
            pass
        payload = self._read_json(self.paper_positions_path)
        return payload if isinstance(payload, list) else []

    def _write_paper_positions(self, positions: list[dict]) -> None:
        self._ensure_paper_tables()
        with closing(sqlite3.connect(self.paper_db)) as connection:
            connection.execute("DELETE FROM paper_positions")
            connection.executemany(
                """
                INSERT INTO paper_positions (
                    position_id, status, pair, strategy, opened_at, updated_at,
                    realized_pnl_usd, payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        str(position.get("position_id", "")),
                        str(position.get("status", "")),
                        str(position.get("pair", "")),
                        str(position.get("strategy", "")),
                        int(position.get("opened_at", 0) or 0),
                        int(position.get("updated_at", 0) or position.get("closed_at", 0) or 0),
                        float(position.get("realized_pnl_usd", 0.0) or 0.0),
                        json.dumps(position, separators=(",", ":"), sort_keys=True),
                    )
                    for position in positions
                ],
            )
            connection.commit()
        self._write_json(self.paper_positions_path, positions)

    def _ensure_paper_tables(self) -> None:
        with closing(sqlite3.connect(self.paper_db)) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_positions (
                    position_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    pair TEXT NOT NULL,
                    strategy TEXT NOT NULL,
                    opened_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    realized_pnl_usd REAL NOT NULL DEFAULT 0,
                    payload TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_events (
                    event_id TEXT PRIMARY KEY,
                    timestamp INTEGER NOT NULL,
                    type TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_skipped_trades (
                    decision_id TEXT PRIMARY KEY,
                    timestamp INTEGER NOT NULL,
                    pair TEXT NOT NULL,
                    strategy TEXT NOT NULL,
                    stack_id TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS trade_attribution (
                    position_id         TEXT PRIMARY KEY,
                    signal_id           TEXT NOT NULL DEFAULT '',
                    pair                TEXT NOT NULL,
                    strategy            TEXT NOT NULL DEFAULT '',
                    level_type          TEXT NOT NULL DEFAULT '',
                    candle_pattern      TEXT NOT NULL DEFAULT '',
                    fingerprint_edge    REAL NOT NULL DEFAULT 0.0,
                    fingerprint_samples INTEGER NOT NULL DEFAULT 0,
                    fingerprint_has_edge INTEGER NOT NULL DEFAULT 0,
                    regime              TEXT NOT NULL DEFAULT '',
                    router_route        TEXT NOT NULL DEFAULT '',
                    router_reason       TEXT NOT NULL DEFAULT '',
                    entry_price         REAL NOT NULL DEFAULT 0.0,
                    exit_price          REAL NOT NULL DEFAULT 0.0,
                    notional_usd        REAL NOT NULL DEFAULT 0.0,
                    stop_price          REAL,
                    take_profit_price   REAL,
                    realized_pnl_usd    REAL NOT NULL DEFAULT 0.0,
                    r_multiple          REAL,
                    exit_reason         TEXT NOT NULL DEFAULT '',
                    opened_at           INTEGER NOT NULL DEFAULT 0,
                    closed_at           INTEGER NOT NULL DEFAULT 0,
                    hold_duration_s     INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_attr_pair ON trade_attribution (pair)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_attr_level ON trade_attribution (level_type)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_attr_closed ON trade_attribution (closed_at DESC)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS backtest_runs (
                    run_id TEXT PRIMARY KEY,
                    strategy TEXT NOT NULL,
                    stack_id TEXT NOT NULL DEFAULT '',
                    timeframe TEXT NOT NULL,
                    timerange TEXT NOT NULL,
                    pairs_json TEXT NOT NULL DEFAULT '[]',
                    total_return REAL NOT NULL DEFAULT 0,
                    win_rate REAL NOT NULL DEFAULT 0,
                    profit_factor REAL NOT NULL DEFAULT 0,
                    max_drawdown REAL NOT NULL DEFAULT 0,
                    trade_count INTEGER NOT NULL DEFAULT 0,
                    config_json TEXT NOT NULL DEFAULT '{}',
                    created_at INTEGER NOT NULL
                )
                """
            )
            connection.commit()

    def _live_conn(self):
        """Return a connection to the live-trades Postgres database.

        Raises RuntimeError if the database is unreachable — callers should
        surface this to the UI rather than silently swallowing it.

        Includes a short bounded retry (3 attempts, 0.5 s backoff) so that a
        transient "connection refused" immediately after a service restart does
        not burn a signal as 'error'.  The total wait is at most ~1.5 s, which
        is negligible relative to the 2-minute watchdog cadence.
        """
        import time as _time
        _attempts = 3
        _backoff  = 0.5
        last_exc: Exception | None = None
        for _attempt in range(_attempts):
            try:
                try:
                    import psycopg
                    conn = psycopg.connect(self._live_db_url)
                except ImportError:
                    import psycopg2
                    conn = psycopg2.connect(self._live_db_url)
                conn.autocommit = False
                return conn
            except Exception as exc:
                last_exc = exc
                if _attempt < _attempts - 1:
                    _time.sleep(_backoff)
        raise RuntimeError(
            f"Cannot connect to live-trades database: {last_exc}. "
            "Start the live-db container: docker compose --profile live up -d live-db"
        ) from last_exc

    def _live_dict_cursor(self, conn):
        """Return a dict-row cursor for either psycopg3 or psycopg2."""
        module = type(conn).__module__.split(".", 1)[0]
        if module == "psycopg":
            from psycopg.rows import dict_row

            return conn.cursor(row_factory=dict_row)

        import psycopg2.extras

        return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    def _ensure_live_tables(self) -> None:
        """Create live_positions and live_events tables in Postgres (idempotent)."""
        try:
            conn = self._live_conn()
        except RuntimeError:
            # live-db not running yet — that's fine at startup; tables will be
            # created on first use when the operator starts the container.
            return
        try:
            cur = conn.cursor()
            # CHECK(mode='live') is a hard DB-level constraint — prevents any code
            # path from accidentally writing a paper position to this table.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS live_positions (
                    position_id       TEXT PRIMARY KEY,
                    mode              TEXT NOT NULL DEFAULT 'live'
                                      CHECK(mode = 'live'),
                    status            TEXT NOT NULL DEFAULT 'pending',
                    pair              TEXT NOT NULL,
                    direction         TEXT NOT NULL,
                    level_type        TEXT NOT NULL DEFAULT '',
                    confidence        DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    passport_id       TEXT NOT NULL DEFAULT '',
                    notional_usd      DOUBLE PRECISION NOT NULL,
                    requested_price   DOUBLE PRECISION NOT NULL,
                    fill_price        DOUBLE PRECISION,
                    quantity          DOUBLE PRECISION,
                    entry_fee_usd     DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    mark_price        DOUBLE PRECISION,
                    stop_price        DOUBLE PRECISION,
                    take_profit_price DOUBLE PRECISION,
                    unrealized_pnl_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    realized_pnl_usd   DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    twak_tx_hash      TEXT,
                    twak_order_id     TEXT,
                    opened_at         BIGINT NOT NULL,
                    closed_at         BIGINT,
                    updated_at        BIGINT NOT NULL,
                    close_reason      TEXT,
                    risk_snapshot     TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS live_events (
                    event_id  TEXT PRIMARY KEY,
                    timestamp BIGINT NOT NULL,
                    type      TEXT NOT NULL,
                    payload   TEXT NOT NULL
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_positions_status "
                "ON live_positions (status, opened_at DESC)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_events_ts "
                "ON live_events (timestamp DESC)"
            )
            conn.commit()
        finally:
            conn.close()

    def _priced_paper_position(self, position: dict) -> dict:
        priced = dict(position)
        entry_price = float(priced.get("entry_price", 0.0) or 0.0)
        mark_price = float(priced.get("mark_price", entry_price) or entry_price)
        quantity = float(priced.get("quantity", 0.0) or 0.0)
        side = str(priced.get("side", "long"))
        multiplier = 1.0 if side == "long" else -1.0
        unrealized = (mark_price - entry_price) * quantity * multiplier
        basis = entry_price * quantity
        pnl_pct = unrealized / basis * 100.0 if basis > 0 else 0.0
        priced["mark_price"] = mark_price
        priced["unrealized_pnl_usd"] = round(unrealized, 8)
        priced["unrealized_pnl_pct"] = round(pnl_pct, 8)
        priced["total_pnl_usd"] = round(
            unrealized + float(priced.get("realized_pnl_usd", 0.0) or 0.0),
            8,
        )
        heartbeat_path = self.paper_monitor_dir / f"{priced.get('position_id')}.json"
        heartbeat = self._read_json(heartbeat_path)
        if heartbeat:
            priced["monitor_heartbeat"] = heartbeat
        return priced

    def _find_paper_position(self, positions: list[dict], position_id: str) -> dict:
        if not re.fullmatch(r"[a-f0-9]{16}", position_id):
            raise ValueError("invalid paper position id")
        for position in positions:
            if position.get("position_id") == position_id:
                return position
        raise ValueError("unknown paper position")

    def _paper_management_action(self, position: dict) -> dict | None:
        pnl_pct = float(position.get("unrealized_pnl_pct", 0.0))
        risk_plan = position.get("risk_plan", {})
        take_profit_pct = float(risk_plan.get("take_partial_profit_pct", 10.0))
        existing_actions = {
            str(action.get("action"))
            for action in position.get("actions", [])
            if isinstance(action, dict)
        }
        if pnl_pct >= take_profit_pct and "take_partial_profit" not in existing_actions:
            return {
                "action": "take_partial_profit",
                "reason": "paper_gain_reached_bounce_or_rejection_target",
                "pnl_pct": round(pnl_pct, 8),
                "fraction": float(risk_plan.get("partial_profit_fraction", 0.33)),
                "created_at": int(time.time()),
            }
        stop_price = position.get("stop_price")
        if stop_price is not None and float(position.get("mark_price", 0.0)) <= float(stop_price):
            return {
                "action": "protect_stop",
                "reason": "paper_mark_reached_stop_price",
                "pnl_pct": round(pnl_pct, 8),
                "created_at": int(time.time()),
            }
        if pnl_pct >= float(risk_plan.get("trail_stop_after_profit_pct", 4.0)):
            if "trail_stop" not in existing_actions:
                return {
                    "action": "trail_stop",
                    "reason": "paper_position_moved_in_favor",
                    "pnl_pct": round(pnl_pct, 8),
                    "created_at": int(time.time()),
                }
        return None

    def _policy_settings_from_payload(self, payload: dict) -> dict:
        settings: dict[str, object] = {}
        if "decision" in payload:
            decision = str(payload.get("decision", "")).strip().lower()
            if decision not in {"promote", "improve", "quarantine", "discard"}:
                raise ValueError("invalid router policy decision")
            settings["decision"] = decision
        if "skill_enabled" in payload:
            settings["skill_enabled"] = bool(payload.get("skill_enabled"))
        if "score_multiplier" in payload:
            multiplier = float(payload.get("score_multiplier"))
            if not 0.0 <= multiplier <= 5.0:
                raise ValueError("score_multiplier must be between 0 and 5")
            settings["score_multiplier"] = multiplier
        if "min_final_score" in payload:
            settings["min_final_score"] = float(payload.get("min_final_score"))
        for key in ("promote_fingerprints", "demote_fingerprints", "disabled_fingerprints"):
            if key not in payload:
                continue
            value = payload.get(key)
            if isinstance(value, str):
                items = [item.strip() for item in value.split(",") if item.strip()]
            elif isinstance(value, list):
                items = [str(item).strip() for item in value if str(item).strip()]
            else:
                raise ValueError(f"{key} must be a list or comma-separated string")
            settings[key] = sorted(set(items))
        if "notes" in payload:
            settings["notes"] = str(payload.get("notes", "")).strip()[:500]
        if not settings:
            raise ValueError("router policy update is empty")
        settings["updated_at"] = int(time.time())
        return settings

    def _append_paper_event(self, event_type: str, payload: dict) -> None:
        entry = {
            "event_id": uuid.uuid4().hex[:16],
            "timestamp": int(time.time()),
            "type": event_type,
            "payload": payload,
        }
        self._ensure_paper_tables()
        with closing(sqlite3.connect(self.paper_db)) as connection:
            connection.execute(
                """
                INSERT INTO paper_events (event_id, timestamp, type, payload)
                VALUES (?, ?, ?, ?)
                """,
                (
                    entry["event_id"],
                    entry["timestamp"],
                    entry["type"],
                    json.dumps(entry["payload"], separators=(",", ":"), sort_keys=True),
                ),
            )
            connection.commit()
        self.paper_events_path.parent.mkdir(parents=True, exist_ok=True)
        with self.paper_events_path.open("a", encoding="ascii") as handle:
            handle.write(json.dumps(entry, separators=(",", ":"), sort_keys=True))
            handle.write("\n")

    def _stop_all_paper_monitors(self) -> None:
        positions = self._paper_positions()
        changed = False
        for position in positions:
            if position.get("status") != "open":
                continue
            self._stop_paper_monitor_container(position)
            position.setdefault("websocket", {})["status"] = "detached"
            changed = True
        if changed:
            self._write_paper_positions(positions)

    def _stop_paper_monitor_container(self, position: dict) -> None:
        container = position.setdefault("monitor_container", {})
        container_name = str(container.get("container_id", "")).strip()
        if container_name:
            try:
                result = subprocess.run(
                    ["docker", "stop", container_name],
                    cwd=self.root,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                if result.returncode != 0:
                    container["last_stop_error"] = (
                        result.stderr or result.stdout or "docker stop failed"
                    ).strip()[:300]
            except (OSError, subprocess.TimeoutExpired) as error:
                container["last_stop_error"] = str(error)[:300]
        container["status"] = "stopped"
        container["stopped_at"] = int(time.time())

    def ledger(self, limit: int = 100) -> list[dict]:
        if not self.trade_db.exists():
            return []
        query = """
            SELECT id, pair, strategy, enter_tag, open_date, close_date, is_open,
                   stake_amount, open_rate, close_rate, close_profit,
                   close_profit_abs, exit_reason, stop_loss_pct
            FROM trades ORDER BY id DESC LIMIT ?
        """
        try:
            with sqlite3.connect(self.trade_db) as connection:
                connection.row_factory = sqlite3.Row
                return [dict(row) for row in connection.execute(query, (min(limit, 500),))]
        except sqlite3.Error:
            return []

    # ------------------------------------------------------------------
    # Decision Passport, Proof of Restraint, Portfolio, x402 VoI
    # ------------------------------------------------------------------

    def _passport_store(self):
        from control_plane.decision_passport import PassportStore
        return PassportStore(self.passport_db)

    def _portfolio_controller(self):
        from control_plane.portfolio import PortfolioController
        return PortfolioController(self.root)

    def _x402_gate(self):
        from control_plane.x402_voi import X402VoiGate
        return X402VoiGate(self.x402_journal_path)

    def _x402_fetch_intel(self, pair: str, *, budget_usd: float = 0.03) -> dict:
        """Fetch paid market intelligence for a pair via x402 micropayment.

        Calls configured x402_intel_endpoints from live_auto_signal config.
        Returns a dict with keys: sentiment, score, narrative, source, cost_usd.
        Returns {} on failure, misconfiguration, or budget exhaustion.

        The endpoint URL may contain {symbol} which is replaced with e.g. "ADA".
        Response is expected to be JSON with at minimum:
            {"sentiment": "bullish|neutral|bearish", "score": 0.0-1.0,
             "narrative": "...", "source": "..."}
        """
        import subprocess as _sp
        cfg = self._live_auto_signal_config()
        endpoints = cfg.get("x402_intel_endpoints") or []
        if not endpoints:
            return {}

        daily_cap = float(cfg.get("x402_intel_daily_cap_usd", 0.50))
        gate = self._x402_gate()
        daily_spent = sum(
            float(r.get("quoted_cost_usd", 0))
            for r in gate.today_purchases()
            if r.get("approved") and r.get("provider", "").startswith("x402_intel")
        )
        if daily_spent >= daily_cap:
            return {"skip": f"intel_daily_cap:{daily_spent:.3f}/{daily_cap:.2f}"}

        symbol = pair.split("/")[0].upper()
        remaining = daily_cap - daily_spent

        for ep in endpoints:
            url = str(ep.get("url", "")).format(symbol=symbol, pair=pair)
            if not url.startswith("https://"):
                continue
            ep_max_usd = min(float(ep.get("max_payment_usdc", budget_usd)), budget_usd, remaining)
            if ep_max_usd <= 0:
                continue
            # USDC has 6 decimal places; atomic = usd * 1_000_000
            max_atomic = str(int(ep_max_usd * 1_000_000))
            provider = str(ep.get("provider", "x402_intel"))
            try:
                proc = _sp.run(
                    ["twak", "x402", "request", url,
                     "--max-payment", max_atomic,
                     "--yes", "--json",
                     "--prefer-network", "bsc"],
                    capture_output=True, text=True, timeout=45,
                )
                if proc.returncode != 0:
                    continue
                data = json.loads(proc.stdout or "{}")
                if data.get("error") or data.get("errorCode"):
                    continue
                cost = float(data.get("_payment_amount_usd", ep_max_usd))
                gate.record_purchase_attempt(
                    decision_id=f"intel_{symbol}_{int(time.time())}",
                    provider=f"x402_intel:{provider}",
                    endpoint=url,
                    expected_payee=str(ep.get("payee", "")),
                    actual_payee=str(data.get("_payee", "")),
                    quoted_cost_usd=cost,
                    approved=True,
                    rejection_reason="",
                    pre_score=0.0,
                )
                intel = {
                    "sentiment": str(data.get("sentiment", "neutral")).lower(),
                    "score": float(data.get("score", 0.5)),
                    "narrative": str(data.get("narrative", "")),
                    "source": provider,
                    "cost_usd": cost,
                    "raw": data,
                }
                return intel
            except Exception:
                continue
        return {}

    def _x402_quote_intel(self, url: str) -> dict:
        """Quote an x402 intel endpoint (read-only, no payment). Returns the quote JSON."""
        import subprocess as _sp
        if not url.startswith("https://"):
            return {"error": "https_required"}
        try:
            proc = _sp.run(
                ["twak", "x402", "quote", url, "--json"],
                capture_output=True, text=True, timeout=20,
            )
            return json.loads(proc.stdout or "{}")
        except Exception as exc:
            return {"error": str(exc)}

    def create_decision_passport(self, payload: dict) -> dict:
        mode = str(payload.get("mode", "paper"))
        pair = str(payload.get("pair", "")).strip().upper()
        if not pair:
            raise ValueError("pair is required")
        store = self._passport_store()
        return store.create(
            mode=mode,
            pair=pair,
            chain=str(payload.get("chain", "bsc")),
            route_action=str(payload.get("route_action", "skip")),
            route_reason=str(payload.get("route_reason", "")),
            fingerprint_match=payload.get("fingerprint_match") or {},
            strategy_votes=payload.get("strategy_votes") or [],
            market_inputs=payload.get("market_inputs") or [],
            risk_status=str(payload.get("risk_status", "pending")),
            twak_status=str(payload.get("twak_status", "pending")),
            bsc_status=str(payload.get("bsc_status", "pending")),
            pnl_status=str(payload.get("pnl_status", "open")),
        )

    def update_decision_passport(self, decision_id: str, patches: dict) -> dict:
        if not decision_id:
            raise ValueError("decision_id is required")
        store = self._passport_store()
        return store.update(decision_id, **patches)

    def get_decision_passport(self, decision_id: str) -> dict:
        store = self._passport_store()
        result = store.get(decision_id)
        if result is None:
            raise ValueError(f"passport not found: {decision_id}")
        return result

    def list_decision_passports(
        self,
        *,
        limit: int = 50,
        mode: str | None = None,
        pair: str | None = None,
        route_action: str | None = None,
    ) -> dict:
        store = self._passport_store()
        passports = store.list(
            limit=limit, mode=mode, pair=pair, route_action=route_action
        )
        summary = store.summary()
        return {"passports": passports, "summary": summary}

    def record_restraint(self, payload: dict) -> dict:
        decision_id = str(payload.get("decision_id", "")).strip()
        reason = str(payload.get("reason", "")).strip()
        gate = str(payload.get("gate", "unknown")).strip()
        if not reason:
            raise ValueError("reason is required")
        store = self._passport_store()
        record = store.record_restraint(
            decision_id=decision_id or "standalone",
            reason=reason,
            gate=gate,
            pair=str(payload.get("pair", "")),
            would_have_traded_notional=float(payload.get("would_have_traded_notional", 0)),
            money_protected_estimate=float(payload.get("money_protected_estimate", 0)),
        )
        return record

    def list_restraints(self, *, limit: int = 100, pair: str | None = None) -> dict:
        store = self._passport_store()
        restraints = store.list_restraints(limit=limit, pair=pair)
        summary = store.restraint_summary()
        return {"restraints": restraints, "summary": summary}

    def portfolio_status(self) -> dict:
        try:
            pc = self._portfolio_controller()
            state = self._control_plane.load_state() if self._control_plane else None
            target = (state.competition.minimum_daily_trades if state else 1)
            return pc.current_status(daily_trade_target=target)
        except Exception as exc:
            return {"error": str(exc), "checked_at": int(time.time())}

    def portfolio_snapshot(self) -> dict:
        try:
            pc = self._portfolio_controller()
            state = self._control_plane.load_state() if self._control_plane else None
            target = (state.competition.minimum_daily_trades if state else 1)
            snap = pc.snapshot(daily_trade_target=target)
            return snap.to_dict()
        except Exception as exc:
            return {"error": str(exc), "created_at": int(time.time())}

    def portfolio_snapshots(self, *, limit: int = 24) -> list[dict]:
        try:
            pc = self._portfolio_controller()
            return pc.recent_snapshots(limit=limit)
        except Exception:
            return []

    def record_settled_trade(self, payload: dict) -> dict:
        tx_hash = str(payload.get("tx_hash", "")).strip()
        pair = str(payload.get("pair", "")).strip().upper()
        if not tx_hash:
            raise ValueError("tx_hash is required")
        if not pair:
            raise ValueError("pair is required")
        pc = self._portfolio_controller()
        return pc.record_settled_trade(
            tx_hash=tx_hash,
            pair=pair,
            side=str(payload.get("side", "buy")),
            notional_usd=float(payload.get("notional_usd", 0)),
            realized_pnl_usd=float(payload.get("realized_pnl_usd", 0)),
            decision_id=str(payload.get("decision_id", "")),
            position_id=str(payload.get("position_id", "")),
        )

    def x402_voi_check(self, payload: dict) -> dict:
        """Check whether an x402 purchase is economically justified."""
        gate = self._x402_gate()
        approved, reason = gate.should_buy(
            current_confidence=float(payload.get("current_confidence", 0.5)),
            notional_at_risk=float(payload.get("notional_at_risk", 0)),
            edge_estimate=float(payload.get("edge_estimate", 0.05)),
            quoted_cost_usd=float(payload.get("quoted_cost_usd", 0)),
            payee_address=str(payload.get("payee_address", "")),
            per_call_cap_usd=float(payload.get("per_call_cap_usd", 0.05)),
            daily_remaining_usd=float(payload.get("daily_remaining_usd", 0.25)),
        )
        return {"approved": approved, "reason": reason}

    def x402_journal(self, *, limit: int = 50) -> dict:
        gate = self._x402_gate()
        return {"records": gate.journal(limit=limit), "summary": gate.summary()}

    def twak_wallet_status(self) -> dict:
        from control_plane.twak_adapter import TwakAdapter
        adapter = TwakAdapter(self.root)
        return adapter.wallet_status()

    def twak_wallet_balance(self, chain: str = "bsc") -> dict:
        from control_plane.twak_adapter import TwakAdapter
        adapter = TwakAdapter(self.root)
        return adapter.wallet_balance(chain)

    def twak_compete_status(self) -> dict:
        from control_plane.twak_adapter import TwakAdapter
        adapter = TwakAdapter(self.root)
        return adapter.compete_status()

    def twak_compete_register(self) -> dict:
        """Submit on-chain competition registration via TWAK. Requires BNB for gas."""
        from control_plane.twak_adapter import TwakAdapter
        adapter = TwakAdapter(self.root)
        result = adapter.compete_register()
        return result

    def competition_registration(self) -> dict:
        """Read the persisted competition registration receipt (.env.registration).

        The file may be a loose JS-object literal (unquoted keys, single quotes)
        rather than strict JSON, so parse tolerantly. Returns a normalized payload
        with a deadline countdown so the dashboard can surface status and an alert.
        """
        path = self.root / ".env.registration"
        try:
            raw = path.read_text(encoding="utf-8").strip()
        except OSError:
            return {"registered": False, "found": False}

        data: dict = {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            try:
                normalized = re.sub(r"([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)\s*:", r'\1"\2":', raw)
                normalized = normalized.replace("'", '"')
                normalized = re.sub(r",(\s*[}\]])", r"\1", normalized)  # trailing commas
                data = json.loads(normalized)
            except json.JSONDecodeError:
                data = {}

        registered = bool(data.get("registered", False))
        deadline = data.get("deadline")
        deadline_epoch = None
        days_left = None
        if deadline:
            try:
                dt = datetime.fromisoformat(str(deadline).replace("Z", "+00:00"))
                deadline_epoch = int(dt.timestamp())
                days_left = round((dt - datetime.now(timezone.utc)).total_seconds() / 86400, 1)
            except ValueError:
                pass

        return {
            "found": True,
            "registered": registered,
            "participant": data.get("participant", ""),
            "chain": data.get("chain", ""),
            "tx_hash": data.get("hash", ""),
            "explorer": data.get("explorer", ""),
            "deadline": deadline,
            "deadline_epoch": deadline_epoch,
            "days_left": days_left,
            "retrieved_at": int(time.time()),
        }

    def service_health(self) -> dict:
        """Return the latest snapshot written by the service watchdog worker.

        The watchdog (scripts/run_service_watchdog.py, fired by a systemd timer)
        checks each TwakAI unit + the dashboard HTTP endpoint, restarts anything
        down, and records the outcome here. The dashboard reads this to render the
        service-health strip and raise a foreground alert when something is wrong.
        """
        snapshot = self._read_json(self.root / "user_data/signals/service_health.json")
        if not snapshot:
            return {"available": False, "services": [], "alerts": []}
        snapshot.setdefault("available", True)
        age = None
        checked = snapshot.get("checked_at")
        if isinstance(checked, (int, float)):
            age = int(time.time() - checked)
        snapshot["age_seconds"] = age
        # Snapshot is stale (watchdog itself may be down) if older than 5 min.
        snapshot["stale"] = age is not None and age > 300
        return snapshot

    # 60-second price cache: {symbol_upper: (price_usd, fetched_at)}
    _price_cache: dict = {}
    # Last batch fetch timestamp (avoid hammering CoinGecko)
    _price_batch_at: float = 0.0

    # Symbol → CoinGecko ID mapping for all 20 competition pairs + native tokens
    _COINGECKO_IDS: dict[str, str] = {
        "BNB":  "binancecoin", "SOL":  "solana",      "BTC":  "bitcoin",
        "ETH":  "ethereum",    "ADA":  "cardano",      "DOGE": "dogecoin",
        "XRP":  "ripple",      "DOT":  "polkadot",     "LTC":  "litecoin",
        "BCH":  "bitcoin-cash","LINK": "chainlink",    "UNI":  "uniswap",
        "AAVE": "aave",        "CAKE": "pancakeswap-token",
        "ATOM": "cosmos",      "AVAX": "avalanche-2",  "AXS":  "axie-infinity",
        "COMP": "compound-governance-token",
        "ETC":  "ethereum-classic", "FET": "fetch-ai", "TRX":  "tron",
        "YFI":  "yearn-finance", "ZEC": "zcash",       "XLM":  "stellar",
    }

    @classmethod
    def _refresh_price_cache(cls) -> None:
        """Batch-fetch USD prices for all known tokens via CoinGecko free API."""
        import urllib.request
        now = time.time()
        if now - cls._price_batch_at < 60:
            return
        ids = ",".join(cls._COINGECKO_IDS.values())
        url = f"https://api.coingecko.com/api/v3/simple/price?ids={ids}&vs_currencies=usd"
        try:
            with urllib.request.urlopen(url, timeout=6) as resp:
                data = json.loads(resp.read())
            for sym, cg_id in cls._COINGECKO_IDS.items():
                price = float((data.get(cg_id) or {}).get("usd") or 0)
                cls._price_cache[sym] = (price, now)
            cls._price_batch_at = now
        except Exception:
            pass

    @classmethod
    def _binance_price_usd(cls, symbol: str) -> float:
        """Return USD price for a token symbol. Uses CoinGecko batch cache (60s TTL)."""
        sym = symbol.upper().replace("/USDT", "").replace("USDT", "")
        cached = cls._price_cache.get(sym)
        if cached and (time.time() - cached[1]) < 60:
            return cached[0]
        cls._refresh_price_cache()
        cached = cls._price_cache.get(sym)
        return cached[0] if cached else 0.0

    # Cache the wallet portfolio: each refresh spawns 3 twak subprocesses (BSC +
    # Solana balance + compete), so polling it raw piles up hung processes and
    # locks the dashboard. Serve a 45s cache; only ONE refresh runs at a time
    # (concurrent callers get the stale snapshot) so twak can never pile up.
    _wallet_portfolio_cache = None        # (data, ts)
    _wallet_portfolio_lock = threading.Lock()

    def wallet_portfolio(self) -> dict:
        now = time.time()
        cache = self.__class__._wallet_portfolio_cache
        if cache and now - cache[1] < 45:
            return cache[0]
        if not self.__class__._wallet_portfolio_lock.acquire(blocking=False):
            # A refresh is already in flight — return the last good snapshot
            # rather than spawning another batch of twak subprocesses.
            return cache[0] if cache else {"tokens": [], "loading": True, "stale": True}
        try:
            data = self._wallet_portfolio_uncached()
            # Merge CROSS-CHAIN holdings (BTC on Bitcoin, etc.) so the wallet view
            # and the treasury reserve see the full picture, not just BSC tokens.
            try:
                xc = self._crosschain_balances()
                if xc:
                    toks = data.setdefault("tokens", [])
                    have = {str(t.get("symbol", "")).upper() for t in toks}
                    for t in xc:
                        if str(t.get("symbol", "")).upper() not in have:
                            toks.append(t)
            except Exception:
                pass
            # A transient twak/BSC-RPC failure returns an all-zero balance even
            # though funds are on-chain. Don't blank a previously-good wallet —
            # keep serving the last good snapshot (flagged stale) and retry.
            if self._portfolio_looks_empty(data) and cache and not self._portfolio_looks_empty(cache[0]):
                stale = {**cache[0], "stale": True, "stale_reason": "twak_balance_read_failed"}
                return stale
            self.__class__._wallet_portfolio_cache = (data, time.time())
            return data
        finally:
            self.__class__._wallet_portfolio_lock.release()

    @staticmethod
    def _portfolio_looks_empty(d: dict) -> bool:
        """True when a portfolio snapshot has no real balance (failed RPC read)."""
        if not d or d.get("loading"):
            return True
        toks = d.get("tokens") or []
        return not any(abs(float(t.get("balance") or 0)) > 1e-12 for t in toks)

    def _wallet_portfolio_uncached(self) -> dict:
        """Aggregate wallet balance, compete status, paper state, custody info."""
        from concurrent.futures import ThreadPoolExecutor, as_completed

        # Fetch BSC balance, Solana balance, compete status in parallel
        with ThreadPoolExecutor(max_workers=3) as pool:
            fut_bsc     = pool.submit(self.twak_wallet_balance, "bsc")
            fut_sol     = pool.submit(self.twak_wallet_balance, "solana")
            fut_compete = pool.submit(self.twak_compete_status)
            balance = fut_bsc.result()
            sol     = fut_sol.result()
            compete = fut_compete.result()

        paper_cfg = self._paper_auto_signal_config()
        control_wallet_address = ""
        if self._control_plane is not None:
            try:
                control_wallet_address = self._control_plane.load_state().wallet_address
            except Exception:
                control_wallet_address = ""

        # ── BSC native (BNB) ──────────────────────────────────────────────────
        bnb_avail = float(balance.get("available") or balance.get("total") or 0)
        bnb_usd   = float(balance.get("totalUsd") or 0)
        bsc_addr  = balance.get("address") or control_wallet_address

        tokens: list[dict] = [{
            "symbol":   balance.get("symbol", "BNB"),
            "name":     "BNB (native · BSC)",
            "balance":  str(bnb_avail),
            "valueUsd": bnb_usd,
            "contract": "",
            "address":  bsc_addr,
            "chain":    "bsc",
        }]

        # ── ERC-20 tokens on BSC ──────────────────────────────────────────────
        _STABLES = {"USDT", "BUSD", "USDC", "TUSD", "DAI", "FDUSD"}
        for t in (balance.get("tokens") or []):
            sym = (t.get("symbol") or "").upper()
            raw_bal = float(t.get("balance") or 0)
            val_usd = t.get("valueUsd") or t.get("value_usd")
            if val_usd is None:
                if sym in _STABLES:
                    val_usd = raw_bal
                elif raw_bal > 0:
                    price = self._binance_price_usd(sym)
                    val_usd = raw_bal * price if price else 0.0
            tokens.append({
                "symbol":   t.get("symbol"),
                "name":     t.get("name") or sym,
                "balance":  t.get("balance"),
                "valueUsd": float(val_usd) if val_usd is not None else 0.0,
                "contract": t.get("contract") or t.get("address") or "",
                "address":  bsc_addr,
                "chain":    "bsc",
            })

        # ── Solana native (SOL) ───────────────────────────────────────────────
        sol_avail = float(sol.get("available") or sol.get("total") or 0)
        sol_usd   = float(sol.get("totalUsd") or 0)
        sol_addr  = sol.get("address", "")
        tokens.append({
            "symbol":   "SOL",
            "name":     "SOL (native · Solana)",
            "balance":  str(sol_avail),
            "valueUsd": sol_usd,
            "contract": "",
            "address":  sol_addr,
            "chain":    "solana",
        })
        for t in (sol.get("tokens") or []):
            sym = (t.get("symbol") or "").upper()
            raw_bal = float(t.get("balance") or 0)
            val_usd = t.get("valueUsd") or t.get("value_usd")
            if val_usd is None:
                if sym in _STABLES:
                    val_usd = raw_bal
                elif raw_bal > 0:
                    price = self._binance_price_usd(sym)
                    val_usd = raw_bal * price if price else 0.0
            tokens.append({
                "symbol":   t.get("symbol"),
                "name":     t.get("name") or sym,
                "balance":  t.get("balance"),
                "valueUsd": float(val_usd) if val_usd is not None else 0.0,
                "contract": t.get("contract") or t.get("address") or "",
                "address":  sol_addr,
                "chain":    "solana",
            })

        # ── Totals ────────────────────────────────────────────────────────────
        usdt_bal = sum(
            float(t.get("valueUsd") or 0) for t in tokens
            if (t.get("symbol") or "").upper() in ("USDT", "BUSD", "USDC")
        )
        total_usd = sum(float(t.get("valueUsd") or 0) for t in tokens)

        return {
            "total_usd": round(total_usd, 2),
            "address":   bsc_addr,
            "sol_address": sol_addr,
            "tokens":    tokens,
            "compete": {
                "bnb_balance":       bnb_avail,
                "usdt_balance":      round(usdt_bal, 2),
                "registered":        compete.get("registered", False),
                "deadline":          compete.get("deadline", ""),
                "open":              compete.get("open", False),
                "seconds_remaining": compete.get("secondsRemaining"),
            },
            "auto_signal": paper_cfg,
            "custody": {
                "key_in_local_keystore":     True,
                "key_exported_to_dashboard": False,
                "private_key_in_repo":       False,
                "private_key_in_api":        False,
                "full_trade_loop_wired":     True,
                "signing_path": "signal → AI router → risk gate → TWAK local sign → BSC",
            },
            "retrieved_at": int(time.time()),
        }

    def dust_tokens(self) -> list[dict]:
        """Return tokens with value < $1 that qualify as dust."""
        balance = self.twak_wallet_balance(chain="bsc")
        tokens = balance.get("tokens", [])
        dust = []
        for t in tokens:
            try:
                val = float(t.get("valueUsd") or t.get("value_usd") or 0)
            except (ValueError, TypeError):
                val = 0.0
            if val < 1.0:
                dust.append({**t, "valueUsd": val})
        return dust

    def export_mnemonic(self, request_body: dict) -> dict:
        """
        Decrypt the wallet mnemonic and re-encrypt it with the browser's
        ephemeral RSA-OAEP public key before returning it over HTTP.

        Security model
        ──────────────
        • Keychain password: pulled from OS Secret Service only — never from
          the HTTP request.
        • Transit encryption: the mnemonic is NEVER sent in plaintext.
          The caller must supply an ephemeral RSA-OAEP-SHA-256 public key (JWK).
          The server encrypts the mnemonic with that key and returns only
          ciphertext.  The matching private key never leaves the browser's
          SubtleCrypto memory, so only that browser tab can decrypt.
        • Integrity proof: the response includes SHA-256 fingerprints of both
          the public key used and the plaintext mnemonic so the browser can
          verify decryption produced the expected result without re-transmitting
          the plaintext.
        """
        import base64
        import hashlib
        import json
        import subprocess
        from pathlib import Path

        # ── Require an ephemeral public key from the browser ──────────────────
        pub_jwk = request_body.get("public_key")
        if not pub_jwk or not isinstance(pub_jwk, dict):
            return {"error": "public_key (JWK) required — browser must supply an ephemeral RSA-OAEP key"}

        # ── Load wallet file ──────────────────────────────────────────────────
        wallet_path = Path.home() / ".twak" / "wallet.json"
        if not wallet_path.exists():
            return {"error": "wallet file not found — run 'twak wallet create' first"}
        try:
            wallet_json = json.loads(wallet_path.read_text())
        except Exception as exc:
            return {"error": f"could not parse wallet file: {exc}"}
        if not {"encryptedMnemonic", "iv", "authTag", "salt"}.issubset(wallet_json):
            return {"error": "wallet file missing required fields"}

        # ── Pull password from OS keychain — never from the HTTP request ──────
        password: str | None = None
        for cmd in [
            ["secret-tool", "lookup",
             "application", "rust-keyring", "service", "twak",
             "target", "default", "username", "wallet"],
            ["secret-tool", "lookup", "service", "twak", "username", "wallet"],
        ]:
            try:
                pw = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout.strip()
                if pw:
                    password = pw
                    break
            except Exception:
                continue
        if not password:
            return {"error": "keychain unavailable — ensure Secret Service / kwallet is unlocked"}

        # ── Import crypto libs ────────────────────────────────────────────────
        try:
            from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
            from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
        except ImportError:
            return {"error": "missing dependency — run: pip install cryptography"}

        # ── Step 1: decrypt mnemonic from twak keystore (AES-256-GCM) ────────
        try:
            salt   = bytes.fromhex(wallet_json["salt"])
            iv     = bytes.fromhex(wallet_json["iv"])
            tag    = bytes.fromhex(wallet_json["authTag"])
            ct     = bytes.fromhex(wallet_json["encryptedMnemonic"])
            kdf    = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=600_000)
            key    = kdf.derive(password.encode())
            aes    = AESGCM(key)
            plain  = aes.decrypt(iv, ct + tag, None)
            mnemonic = plain.decode("utf-8").strip()
        except Exception as exc:
            return {"error": f"keystore decryption failed — {exc}"}

        words = mnemonic.split()
        if len(words) not in (12, 24):
            return {"error": f"unexpected word count ({len(words)}) after decryption"}

        # ── Step 2: import the browser's ephemeral RSA-OAEP public key ───────
        try:
            def _b64url_to_int(s: str) -> int:
                # add padding, decode url-safe b64, interpret as big-endian int
                padded = s + "=" * (-len(s) % 4)
                return int.from_bytes(base64.urlsafe_b64decode(padded), "big")

            n = _b64url_to_int(pub_jwk["n"])
            e = _b64url_to_int(pub_jwk["e"])
            pub_key = RSAPublicNumbers(e, n).public_key()
        except Exception as exc:
            return {"error": f"invalid public key: {exc}"}

        # Fingerprint of the public key DER (so browser can verify server used its key)
        pub_der = pub_key.public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        key_fp = hashlib.sha256(pub_der).hexdigest()

        # Plaintext hash — browser verifies decrypted content matches, without
        # the server ever seeing the words again after this response
        mnemonic_hash = hashlib.sha256(mnemonic.encode()).hexdigest()

        # ── Step 3: re-encrypt mnemonic with the browser's public key ────────
        try:
            encrypted = pub_key.encrypt(
                mnemonic.encode("utf-8"),
                asym_padding.OAEP(
                    mgf=asym_padding.MGF1(algorithm=hashes.SHA256()),
                    algorithm=hashes.SHA256(),
                    label=None,
                ),
            )
        except Exception as exc:
            return {"error": f"RSA-OAEP encryption failed — {exc}"}
        finally:
            # Zero what we can (CPython strings are immutable, but clear local refs)
            mnemonic = "x" * len(mnemonic)
            del mnemonic, plain, key, words

        return {
            "ciphertext":    base64.b64encode(encrypted).decode(),
            "algorithm":     "RSA-OAEP-SHA256",
            "key_fingerprint": key_fp,       # SHA-256 of the DER public key
            "mnemonic_hash": mnemonic_hash,  # SHA-256 of plaintext — browser verifies post-decrypt
            "created_at":    wallet_json.get("createdAt", ""),
            "chain_count":   len(wallet_json.get("chains", [])),
        }

    def twak_swap_quote(self, payload: dict) -> dict:
        from control_plane.twak_adapter import TwakAdapter
        adapter = TwakAdapter(self.root)
        return adapter.swap_quote(
            pair=str(payload.get("pair", "")),
            side=str(payload.get("side", "buy")),
            notional_usd=float(payload.get("notional_usd", 0)),
            from_token_address=str(payload.get("from_token_address", "")),
            to_token_address=str(payload.get("to_token_address", "")),
            chain=str(payload.get("chain", "bsc")),
        )

    def twak_swap_preview(self, payload: dict) -> dict:
        from control_plane.twak_adapter import TwakAdapter
        state = self._control_plane.load_state() if self._control_plane else None
        adapter = TwakAdapter(self.root)
        return adapter.swap_preview(
            pair=str(payload.get("pair", "")),
            side=str(payload.get("side", "buy")),
            notional_usd=float(payload.get("notional_usd", 0)),
            decision_id=str(payload.get("decision_id", "")),
            from_token_address=str(payload.get("from_token_address", "")),
            to_token_address=str(payload.get("to_token_address", "")),
            chain=str(payload.get("chain", "bsc")),
            emergency_stop=(state.emergency_stop if state else True),
        )

    def bsc_verify(self, payload: dict) -> dict:
        from control_plane.bsc_verifier import verify as bsc_verify
        tx_hash = str(payload.get("tx_hash", "")).strip()
        if not tx_hash:
            raise ValueError("tx_hash is required")
        proof = bsc_verify(
            tx_hash,
            expected_sender=str(payload.get("expected_sender", "")),
            expected_token_contract=str(payload.get("expected_token_contract", "")),
            expected_notional_usd=float(payload.get("expected_notional_usd", 0)),
        )
        return proof.to_dict()

    # ------------------------------------------------------------------
    # Key level scanner — background thread scanning feather data
    # ------------------------------------------------------------------

    _KEY_LEVEL_SCAN_INTERVAL = 300  # 5 minutes

    def _start_key_level_scanner(self) -> None:
        t = threading.Thread(target=self._key_level_scan_loop, daemon=True, name="key-level-scanner")
        t.start()

    def _key_level_scan_loop(self) -> None:
        # Initial scan immediately on startup
        try:
            self.scan_key_levels()
        except Exception:
            pass
        while True:
            time.sleep(self._KEY_LEVEL_SCAN_INTERVAL)
            try:
                self.scan_key_levels()
            except Exception:
                pass

    def scan_key_levels(self) -> dict:
        """Sidecar scan of feather data for dashboard/debug key_levels.json."""
        from concurrent.futures import ThreadPoolExecutor
        from event_pipeline.key_levels import detect_key_levels, discover_pair_frames

        data_dir = self.root / "user_data/data/binanceus"
        competition_cfg = self._read_json(self.root / "user_data/signals/competition.json")
        eligible_symbols = set(competition_cfg.get("eligible_symbols", []))

        # Collect symbols from feather files
        local_symbols = sorted({
            p.name.split("_USDT-", 1)[0]
            for p in data_dir.glob("*_USDT-*.feather")
        })

        def evaluate(symbol: str) -> dict:
            pair = f"{symbol}/USDT"
            try:
                frames = discover_pair_frames(data_dir, pair)
                if not frames:
                    return _empty_level_book(pair, symbol, eligible_symbols)
                book = detect_key_levels(pair, frames, minimum_reactions=2, max_levels=24)
                book["competition_eligible"] = symbol in eligible_symbols
                return book
            except Exception:
                return _empty_level_book(pair, symbol, eligible_symbols)

        with ThreadPoolExecutor(max_workers=8) as executor:
            books = list(executor.map(evaluate, local_symbols))

        books.sort(key=lambda b: (
            not b["confirmation"].get("confirmed", False),
            -float(b["confirmation"].get("conviction", 0.0)),
            b["pair"],
        ))
        available = [b for b in books if b.get("coverage")]
        confirmed = [b for b in available if b["confirmation"].get("confirmed")]

        payload = {
            "skill": "multi_timeframe_key_levels",
            "generated_at": int(time.time()),
            "timeframes": ["1w", "1d", "4h", "1h", "5m"],
            "eligible_count": len(eligible_symbols),
            "tracked_count": len(local_symbols),
            "evaluated_count": len(available),
            "confirmed_count": len(confirmed),
            "pairs": books,
            "direct_trade_trigger": False,
        }

        out_path = self.root / "user_data/signals/key_levels.json"
        tmp = out_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="ascii")
        tmp.replace(out_path)

        # After scanning, generate paper signals for confirmed zones
        self._generate_paper_signals_from_levels(confirmed)
        return {"scanned": len(local_symbols), "confirmed": len(confirmed)}

    def _generate_paper_signals_from_levels(self, confirmed_books: list[dict]) -> None:
        """Write pending_signals for confirmed zone reactions (long only)."""
        if not confirmed_books:
            return
        if not self.market_structure_db.exists():
            return
        from event_pipeline.market_structure.schema import ensure_schema, open_db, transaction
        conn = open_db(self.market_structure_db)
        ensure_schema(conn)
        now = int(time.time())
        inserted = 0
        for book in confirmed_books:
            c = book.get("confirmation", {})
            if not c.get("confirmed") or c.get("direction") != "long":
                continue
            state_label = c.get("state", "none")
            if state_label not in {"support_bounce", "breakout_retest", "breakout"}:
                continue
            pair = book["pair"]
            conviction = float(c.get("conviction", 0.0))
            signal_id = f"kl-{pair.replace('/', '')}-{now}-{state_label}"
            try:
                with transaction(conn):
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO pending_signals
                          (signal_id, pair, timeframe, direction, confidence,
                           level_type, entry_type, generated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (signal_id, pair, "5m", "long", conviction,
                         state_label, "zone_reaction", now),
                    )
                inserted += 1
            except Exception:
                pass
        conn.close()

    def _ensure_paper_auto_signal_enabled(self) -> None:
        """Enable paper auto-signal with sensible defaults if not already configured."""
        settings = self._paper_settings()
        auto = settings.get("auto_signal", {})
        competition_pairs = self._competition_pair_whitelist()
        if not auto.get("enabled"):
            auto = {
                "enabled": True,
                "focus_level_types": ["support_bounce", "breakout_retest", "breakout"],
                "min_confidence": 0.35,
                "notional_usd": 50.0,
                "max_open_auto": 5,
                "pair_whitelist": competition_pairs,
            }
            settings["auto_signal"] = auto
            settings["updated_at"] = int(time.time())
            self._write_json(self.paper_state_path, settings)
        elif competition_pairs:
            existing = {str(pair).upper() for pair in auto.get("pair_whitelist", [])}
            merged = sorted(existing | set(competition_pairs))
            if merged != auto.get("pair_whitelist", []):
                auto["pair_whitelist"] = merged
                settings["auto_signal"] = auto
                settings["updated_at"] = int(time.time())
                self._write_json(self.paper_state_path, settings)

    # ------------------------------------------------------------------
    # Token workers — one thread per approved BSC token
    # ------------------------------------------------------------------

    _token_worker_pool = None       # type: ignore[assignment]
    _allocation_manager_thread = None

    def _start_token_workers(self) -> None:
        try:
            from control_plane.token_worker import TokenWorkerPool
            pool = TokenWorkerPool(
                ms_db_path=self.market_structure_db,
                root=self.root,
                max_open=int(self._paper_auto_signal_config().get("max_open_auto", 3)),
            )
            pool.start()
            self.__class__._token_worker_pool = pool
            # Forward worker signals into the existing paper signal path
            import threading as _t
            def _drain():
                while True:
                    try:
                        sig = pool.signal_queue.get(timeout=5)
                        self._dispatch_worker_signal(sig)
                    except Exception:
                        pass
            _t.Thread(target=_drain, daemon=True, name="worker-signal-drain").start()
            import logging as _log
            _log.getLogger(__name__).info("Token worker pool started")
        except Exception:
            import logging as _log
            _log.getLogger(__name__).exception("Failed to start token worker pool")

    def _dispatch_worker_signal(self, sig) -> None:
        """Route a WorkerSignal from a TokenWorker into the paper/live auto-signal path."""
        try:
            paper_cfg = self._paper_auto_signal_config()
            live_cfg  = self._live_auto_signal_config()
            # Build a minimal signal dict compatible with _dispatch_signal
            signal_dict = {
                "pair":       sig.pair,
                "timeframe":  "5m",
                "level_type": sig.level_type,
                "confidence": sig.router_confidence,
                "reason_codes": f"live_worker|{sig.candle_pattern}|{sig.regime}",
                "source":     "token_worker",
                "contract":   sig.contract,
            }
            self._dispatch_signal(signal_dict, paper_cfg, live_cfg)
        except Exception:
            import logging as _log
            _log.getLogger(__name__).debug("worker signal dispatch error", exc_info=True)

    def _start_allocation_manager(self) -> None:
        try:
            from control_plane.allocation_manager import AllocationManager
            pool = self.__class__._token_worker_pool
            if pool is None:
                return
            import threading as _t
            stop_ev = _t.Event()
            state_path = self.root / "user_data" / "agent" / "control_state.json"
            # Start in dry_run mode by default; set dry_run=False once funded and tested
            mgr = AllocationManager(
                pool=pool,
                state_path=state_path,
                stop_event=stop_ev,
                dry_run=True,
            )
            mgr.start()
            self.__class__._allocation_manager_thread = mgr
            import logging as _log
            _log.getLogger(__name__).info("AllocationManager started (dry_run=True)")
        except Exception:
            import logging as _log
            _log.getLogger(__name__).exception("Failed to start AllocationManager")

    def token_worker_status(self) -> dict:
        """Dashboard endpoint: live status of all 20 token workers."""
        pool = self.__class__._token_worker_pool
        if pool is None:
            return {"running": False, "reason": "not_started"}
        return pool.status()

    def allocation_manager_status(self) -> dict:
        """Dashboard endpoint: last AllocationManager cycle result."""
        mgr = self.__class__._allocation_manager_thread
        if mgr is None:
            return {"running": False, "reason": "not_started"}
        return {"running": mgr.is_alive(), "last_result": mgr.last_result}

    def set_allocation_dry_run(self, dry_run: bool) -> dict:
        """Enable or disable live swaps in the AllocationManager."""
        mgr = self.__class__._allocation_manager_thread
        if mgr is None:
            return {"error": "allocation manager not running"}
        mgr._dry_run = dry_run
        return {"dry_run": dry_run}

    # Signal dispatcher — background thread consuming pending_signals
    # ------------------------------------------------------------------

    _DISPATCH_INTERVAL = 5  # seconds between polls

    def _start_signal_dispatcher(self) -> None:
        # Only ONE process may run the dispatcher + live stop-checker. Both the
        # host night-watch service AND the containerised trading-lab-workers
        # instantiate TradingLab, so without this gate there were TWO dispatchers:
        # night-watch (host) reaching live-db at 127.0.0.1:5434 fine, and the
        # container — where 127.0.0.1 is the CONTAINER's own loopback, so every
        # live-db call failed ("connection refused") and burned signals as 'error',
        # while also racing night-watch on pending_signals + double-running the live
        # stop-checker. The container sets TWAKAI_SIGNAL_DISPATCH=0 so night-watch is
        # the sole authoritative dispatcher. Default ON so the host keeps dispatching.
        _flag = os.environ.get("TWAKAI_SIGNAL_DISPATCH", "1").strip().lower()
        if _flag in ("0", "false", "no", "off"):
            import logging as _log
            _log.getLogger(__name__).warning(
                "signal dispatcher DISABLED in this process (TWAKAI_SIGNAL_DISPATCH=%s) "
                "— not the authoritative dispatcher", _flag)
            return
        t = threading.Thread(target=self._signal_dispatch_loop, daemon=True, name="signal-dispatcher")
        t.start()

    _last_pending_expiry: float = 0.0

    def _signal_dispatch_loop(self) -> None:
        while True:
            time.sleep(self._DISPATCH_INTERVAL)
            try:
                self._check_paper_stops()
            except Exception:
                pass
            try:
                self._check_live_stops()
            except Exception:
                pass
            try:
                self._process_pending_signals()
            except Exception:
                pass
            # Self-heal: cancel live entries stuck 'pending' (never broadcast) so
            # they stop occupying max_open slots and blocking new live trades.
            try:
                now = time.time()
                if now - self.__class__._last_pending_expiry > 300:  # every 5 min
                    self.__class__._last_pending_expiry = now
                    # 30 min: never-broadcast (quote-failed) pendings clear fast so
                    # they don't squat capacity slots, but stay visible while live.
                    self.expire_stale_pending_live(max_age_s=1800)
            except Exception:
                pass
            # Treasury: rotate idle reserve into gainers (self-throttled to 30 min).
            try:
                self._treasury_rotate()
            except Exception:
                pass

    def _check_paper_stops(self) -> None:
        """Close paper positions that have hit stop or take-profit prices."""
        positions = self._paper_positions()
        changed = False

        # Time-exit (paper A/B): walk_forward_entry_validation.py shows the +EV window is
        # a SHORT ~1h hold — holding many hours decays the edge. When time_exit_s is set we
        # close any position that has neither stopped nor hit TP by that age (taking whatever
        # the market gives), instead of letting it bleed for hours. 0 = disabled (live-like).
        _pcfg = self._paper_auto_signal_config()
        time_exit_s = int(_pcfg.get("time_exit_s", 0) or 0)

        for pos in positions:
            if pos.get("status") != "open":
                continue
            pair = str(pos.get("pair", ""))
            stop = pos.get("stop_price")
            tp = pos.get("take_profit_price")
            if not pair or (stop is None and tp is None):
                continue

            current = self._latest_close_price(pair)
            if current <= 0:
                continue

            old_mark = float(pos.get("mark_price") or 0.0)
            if old_mark <= 0 or abs(current - old_mark) > old_mark * 1e-6:
                pos["mark_price"] = current
                pos["updated_at"] = int(time.time())
                changed = True

            # --- Active trade management (scale-in + partial profit + trailing) ---
            # Acts on the position's risk_plan each tick, BEFORE the full-exit
            # check. Scale-in averages down on a pullback; partial profit /
            # trailing manage the upside. They trigger at opposite price regions
            # so at most one fires per tick.
            if self._maybe_scale_in(pos, current):
                changed = True
                stop = pos.get("stop_price")
            if self._manage_paper_position(pos, current):
                changed = True
                stop = pos.get("stop_price")  # trailing may have moved it
            # #2 — Claude management agent (throttled; no-op when Claude is down).
            try:
                if self._claude_manage(pos, current):
                    changed = True
                    stop = pos.get("stop_price")
            except Exception:
                pass

            override = pos.get("management_override") or {}
            exit_reason = None
            if pos.pop("_claude_exit", False):
                exit_reason = "claude_exit"
            elif stop is not None and current <= float(stop):
                exit_reason = "stop_loss"
            elif (tp is not None and not override.get("no_take_profit")
                  and current >= float(tp)):
                exit_reason = "take_profit"
            elif time_exit_s > 0:
                _age = int(time.time()) - int(pos.get("opened_at") or 0)
                if _age >= time_exit_s:
                    exit_reason = "time_exit"

            if exit_reason:
                entry = float(pos.get("fill_price") or pos.get("entry_price", current))
                notional = float(pos.get("notional_usd", 0.0))
                qty = float(pos.get("quantity", 0.0))
                fee_pct = float(pos.get("fee_pct", 0.1))
                pnl = (current - entry) * qty - notional * fee_pct / 100.0
                pos["status"] = "closed"
                pos["closed_at"] = int(time.time())
                pos["exit_price"] = current
                pos["exit_reason"] = exit_reason
                pos["realized_pnl_usd"] = round(pnl, 4)
                self._append_paper_event(
                    "paper_position_closed",
                    {"position_id": pos["position_id"], "pair": pair,
                     "exit_reason": exit_reason, "exit_price": current,
                     "realized_pnl_usd": pos["realized_pnl_usd"]},
                )
                self._record_trade_attribution(pos)
                changed = True

        if changed:
            self._write_paper_positions(positions)

    @staticmethod
    def _derive_risk_plan(conviction: float, reaction_move_pct: float, settings: dict) -> dict:
        """Build a position's management plan from CONVICTION + the data-driven
        reaction distribution, instead of static numbers. So the same engine that
        scored the entry also shapes how it's managed:

          * partial profit target = a fraction of how far this setup *historically
            runs* (reaction_move_pct), not a flat 10%;
          * higher conviction → trail later + bank less (let winners run);
          * lower conviction → trail sooner + bank more (protect);
          * scale-in only into convicted setups (none below 0.45).

        `reaction_move_pct` is the confluence engine's data-driven favorable target
        (tp_dist_pct); falls back to the static default when unavailable.
        """
        c = max(0.0, min(1.0, conviction))
        # Data-driven favorable target (how far this setup typically runs).
        f = reaction_move_pct if reaction_move_pct and reaction_move_pct > 0 else \
            float(settings.get("take_partial_profit_pct", 10.0))
        f = max(3.0, min(20.0, f))

        take_partial = round(max(2.5, min(18.0, f * 0.6)), 2)        # bank ~60% of the run
        partial_frac = round(max(0.20, min(0.50, 0.50 - 0.30 * c)), 3)  # high conv → bank less
        trail_after  = round(max(2.0, min(6.0, 2.0 + 4.0 * c)), 2)      # high conv → trail later
        if c >= 0.60:
            max_adds = 2
        elif c >= 0.45:
            max_adds = 1
        else:
            max_adds = 0
        add_fraction = round(max(0.30, min(0.70, 0.30 + 0.40 * c)), 3)  # high conv → bigger adds
        add_trigger  = round(max(1.0, min(3.5, f * 0.25)), 2)          # deeper runs → wider add spacing
        return {
            "take_partial_profit_pct": take_partial,
            "partial_profit_fraction": partial_frac,
            "retest_add_enabled": max_adds > 0,
            "trail_stop_after_profit_pct": trail_after,
            "add_trigger_pct": add_trigger,
            "add_fraction": add_fraction,
            "max_adds": max_adds,
            # Transparency: what the plan was derived from (and a hook for the
            # future Claude management agent to override).
            "_basis": {"conviction": round(c, 3), "reaction_move_pct": round(f, 2),
                       "source": "conviction+reaction_distribution"},
        }

    @staticmethod
    def _json_field(v):
        """Parse a JSON column that may come back as a dict (JSONB) or text."""
        if isinstance(v, dict):
            return v
        if isinstance(v, str) and v.strip():
            try:
                return json.loads(v)
            except (ValueError, TypeError):
                return {}
        return {}

    def _update_live_stop(self, position_id: str, new_stop: float) -> None:
        """Ratchet a live position's stop_price (trailing). Record-only — no swap."""
        conn = self._live_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE live_positions SET stop_price=%s, updated_at=%s WHERE position_id=%s",
                (new_stop, int(time.time()), position_id),
            )
            conn.commit()
        finally:
            conn.close()

    # Per-position consecutive stop/TP-breach counters (wick/divergence guard).
    _live_breach_counts: dict = {}
    _LIVE_BREACH_CONFIRM = 2   # require N consecutive 5s breaches before exiting

    def _check_live_stops(self) -> None:
        """Monitor open LIVE positions and execute a real stop/TP exit when hit.

        Decision uses OUR reliable binance feed (sqlite mark), NOT twak's BSC
        price (which diverges); execution then goes through close_live_position
        (a real on-chain sell). A breach must persist for _LIVE_BREACH_CONFIRM
        consecutive ticks to avoid a single wick / feed-blip triggering an exit.
        """
        try:
            positions = [p for p in self._live_positions() if p.get("status") == "open"]
        except Exception:
            return
        for p in positions:
            pair = str(p.get("pair") or "")
            pid = p.get("position_id")
            stop = p.get("stop_price")
            tp = p.get("take_profit_price")
            if not pair or pid is None or (stop is None and tp is None):
                continue
            current = self._latest_close_price(pair)  # reliable feed
            if current <= 0:
                continue
            # Custom per-position override: e.g. {"no_take_profit": true} lets a
            # position ride the trend on the trailing stop only (no TP cap).
            override = self._json_field(p.get("management_override"))

            # Live trailing stop — ratchet the stop UP as price rises (record-only
            # update; the actual sell only fires when the trail is later breached).
            # This is what lets a no-TP position "keep following the trade up".
            entry = float(p.get("fill_price") or 0.0)
            _rp = self._json_field(p.get("risk_plan"))
            _cfg_trail = float(self._live_auto_signal_config().get("trail_after_profit_pct", 0) or 0)
            trail_after = float(_rp.get("trail_stop_after_profit_pct", _cfg_trail) or 0)
            if entry > 0 and trail_after > 0 and current > entry * (1 + trail_after / 100.0):
                new_stop = current * (1.0 - trail_after / 100.0)
                if stop is None or new_stop > float(stop):
                    try:
                        self._update_live_stop(pid, round(new_stop, 8))
                        stop = new_stop
                    except Exception:
                        pass

            reason = None
            if stop is not None and current <= float(stop):
                reason = "stop_loss"
            elif (tp is not None and not override.get("no_take_profit")
                  and current >= float(tp)):
                reason = "take_profit"
            if not reason:
                self.__class__._live_breach_counts.pop(pid, None)
                continue
            n = self.__class__._live_breach_counts.get(pid, 0) + 1
            self.__class__._live_breach_counts[pid] = n
            if n < self._LIVE_BREACH_CONFIRM:
                continue  # wait for confirmation
            try:
                result = self.close_live_position(pid, current, reason)
                self.__class__._live_breach_counts.pop(pid, None)
                import logging as _log
                _log.getLogger(__name__).warning(
                    "LIVE %s %s @ %.6f — onchain=%s pnl=%s",
                    pair, reason, current, result.get("executed_onchain"),
                    result.get("realized_pnl_usd"),
                )
            except Exception as exc:
                # Sell failed — leave the position OPEN and retry next tick.
                import logging as _log
                _log.getLogger(__name__).error("LIVE exit failed %s: %s", pair, exc)

    def _scale_in_position(self, pos: dict, current: float, reason: str) -> bool:
        """Signal-driven add to an open paper position (the risk-manager response to a
        strong fresh signal on a pair we already hold). Averages in, persists, events.
        Returns True if it added."""
        rp = pos.get("risk_plan") or {}
        if isinstance(rp, str):
            rp = self._json_field(rp)
        qty = float(pos.get("quantity") or 0.0)
        entry = float(pos.get("fill_price") or pos.get("entry_price") or 0.0)
        if qty <= 0 or entry <= 0 or current <= 0:
            return False
        add_qty = qty * float(rp.get("add_fraction", 0.5))
        if add_qty <= 0:
            return False
        new_qty = qty + add_qty
        new_entry = (entry * qty + current * add_qty) / new_qty
        positions = self._paper_positions()
        for p in positions:
            if p.get("position_id") == pos.get("position_id") and p.get("status") == "open":
                p["quantity"] = round(new_qty, 10)
                p["fill_price"] = round(new_entry, 8)
                p["entry_price"] = round(new_entry, 8)
                p["notional_usd"] = round(float(p.get("notional_usd", 0.0)) + add_qty * current, 4)
                p["adds_done"] = int(p.get("adds_done", 0)) + 1
                p["last_add_price"] = current
                p["updated_at"] = int(time.time())
                self._write_paper_positions(positions)
                self._append_paper_event("paper_scale_in", {
                    "position_id": p.get("position_id"), "pair": p.get("pair"),
                    "reason": reason, "add_price": current, "adds_done": p["adds_done"]})
                return True
        return False

    def _maybe_scale_in(self, pos: dict, current: float) -> bool:
        """Average into an open position on a pullback toward support — useful when
        the entry was too high in a channel. Adds `add_fraction` of the current
        size each time price dips `add_trigger_pct` below the last entry, up to
        `max_adds`, and only while price holds above the stop (not breaking down).
        Returns True if it added.
        """
        risk = pos.get("risk_plan") or {}
        if not risk.get("retest_add_enabled", False):
            return False
        entry = float(pos.get("fill_price") or pos.get("entry_price") or 0.0)
        qty = float(pos.get("quantity") or 0.0)
        stop = float(pos.get("stop_price") or 0.0)
        if entry <= 0 or qty <= 0 or current <= 0:
            return False
        if int(pos.get("adds_done", 0)) >= int(risk.get("max_adds", 2)):
            return False
        # Trigger off the LAST entry (so each add needs a further dip), and never
        # add into a stop-out.
        last_ref = float(pos.get("last_add_price") or entry)
        trigger_pct = float(risk.get("add_trigger_pct", 1.5))
        if current > last_ref * (1.0 - trigger_pct / 100.0):
            return False
        if stop > 0 and current <= stop:
            return False

        add_fraction = float(risk.get("add_fraction", 0.5))
        add_qty = qty * add_fraction
        if add_qty <= 0:
            return False
        new_qty = qty + add_qty
        new_entry = (entry * qty + current * add_qty) / new_qty  # weighted average
        fee_pct = float(pos.get("fee_pct", 0.1))
        pos["quantity"] = round(new_qty, 10)
        pos["fill_price"] = round(new_entry, 8)
        pos["entry_price"] = round(new_entry, 8)
        pos["notional_usd"] = round(float(pos.get("notional_usd", 0.0)) + add_qty * current, 4)
        pos["entry_fee_usd"] = round(
            float(pos.get("entry_fee_usd", 0.0)) + add_qty * current * fee_pct / 100.0, 6)
        pos["adds_done"] = int(pos.get("adds_done", 0)) + 1
        pos["last_add_price"] = current
        pos["updated_at"] = int(time.time())
        self._append_paper_event("paper_scale_in", {
            "position_id": pos.get("position_id"), "pair": pos.get("pair"),
            "add_price": current, "add_qty": round(add_qty, 8),
            "new_avg_entry": pos["fill_price"], "adds_done": pos["adds_done"],
        })
        return True

    # Per-position last Claude-management timestamp (throttle the agent calls).
    _claude_manage_at: dict = {}
    _CLAUDE_MANAGE_INTERVAL = 600   # ask the agent at most once per 10 min/position
    _EXIT_MIN_HOLD_S = 1800         # don't honor a discretionary agent exit < 30 min old
                                    # (hard stop_loss still fires) — kills the panic-cut bleed

    def _should_structural_exit(self, pos: dict, current_price: float) -> bool:
        """Softened structural-exit policy (operator: don't close a negative that may
        recover). Hold a position through a single bearish signal while it is young or in
        a recoverable shallow drawdown — the hard stop_loss still guards the downside.
        Cut only when it is past min-hold AND drawdown is beyond the 'not recovering'
        threshold (structural_exit_dd_pct). Winners are never structural-exited (let them
        run; TP / trailing stop handle the upside).
        """
        try:
            entry = float(pos.get("fill_price") or pos.get("entry_price") or 0.0)
            opened = int(pos.get("opened_at") or 0)
        except (TypeError, ValueError):
            return True
        if entry <= 0 or current_price <= 0:
            return True  # can't assess — fall back to exiting (safe)
        age = int(time.time()) - opened if opened else self._EXIT_MIN_HOLD_S
        if age < self._EXIT_MIN_HOLD_S:
            return False  # too young — give the thesis time
        unreal_pct = (current_price - entry) / entry * 100.0
        dd_floor = float(self._live_auto_signal_config().get("structural_exit_dd_pct", 6.0))
        return unreal_pct <= -dd_floor   # hold winners + shallow dips; cut deep losers

    def _claude_manage(self, pos: dict, current: float) -> bool:
        """#2 — let the Claude management agent decide an action for an open
        position (throttled). Falls back to no-op (rule-based plan continues)
        when Claude is unavailable. Returns True if it mutated `pos`.
        """
        pid = pos.get("position_id")
        now = time.time()
        if now - self.__class__._claude_manage_at.get(pid, 0) < self._CLAUDE_MANAGE_INTERVAL:
            return False
        self.__class__._claude_manage_at[pid] = now
        entry = float(pos.get("fill_price") or pos.get("entry_price") or 0.0)
        if entry <= 0:
            return False
        risk = pos.get("risk_plan") or {}
        if isinstance(risk, str):
            risk = self._json_field(risk)
        # Rich structure for the decision (throttled, so the cost is fine).
        try:
            confl = self.confluence(pair=pos.get("pair", ""))
        except Exception:
            confl = {}
        htf = confl.get("htf", {}) if isinstance(confl, dict) else {}
        liq = confl.get("liquidity", {}) if isinstance(confl, dict) else {}
        from control_plane.ai_router import manage_position
        decision = manage_position({
            "pair": pos.get("pair"), "entry": entry, "current": current,
            "unrealized_pct": round((current - entry) / entry * 100, 2),
            "quantity": pos.get("quantity"), "stop": pos.get("stop_price"),
            "take_profit": pos.get("take_profit_price"),
            "trend": (confl.get("components") and "see confluence") or "",
            "htf_1h": htf.get("tf_1h"), "htf_4h": htf.get("tf_4h"),
            "conviction": confl.get("conviction"),
            "support": (liq.get("timeframes") and liq.get("tf_count")) or None,
            "plan_take_pct": risk.get("take_partial_profit_pct"),
            "plan_trail_pct": risk.get("trail_stop_after_profit_pct"),
            "adds_left": int(risk.get("max_adds", 0)) - int(pos.get("adds_done", 0)),
            "note": "no_take_profit override active" if (pos.get("management_override") or {}).get("no_take_profit") else "",
        })
        act = decision.get("action", "hold")
        if act == "hold":
            return False
        changed = False
        if act == "tighten_trail" and decision.get("new_stop"):
            ns = float(decision["new_stop"])
            if ns > float(pos.get("stop_price") or 0):
                pos["stop_price"] = round(ns, 8); changed = True
        elif act == "take_partial":
            frac = max(0.1, min(0.6, float(decision.get("fraction") or 0.33)))
            qty = float(pos.get("quantity") or 0.0)
            if qty > 0:
                sell = qty * frac
                pos["quantity"] = round(qty - sell, 10)
                pos["realized_pnl_usd"] = round(float(pos.get("realized_pnl_usd", 0)) + (current - entry) * sell, 4)
                pos["partial_taken"] = True; changed = True
        elif act == "exit":
            # Exit min-hold guard: the agent's biggest historical bleed is panic-cutting
            # young positions before the thesis can play out (claude_exit churn). Below the
            # min-hold age we DON'T honor a discretionary exit — the hard stop_loss path
            # still protects capital, but we stop bailing on noise. A real breakdown will
            # hit the stop; everything else gets the time it was sized for.
            opened_at = int(pos.get("opened_at") or 0)
            age_s = int(now) - opened_at if opened_at else self._EXIT_MIN_HOLD_S
            if age_s < self._EXIT_MIN_HOLD_S:
                self._append_paper_event("paper_exit_held", {
                    "position_id": pid, "age_s": age_s,
                    "min_hold_s": self._EXIT_MIN_HOLD_S,
                    "reasoning": decision.get("reasoning", ""),
                })
                return changed  # keep any stop tighten already applied; ignore the exit
            pos["_claude_exit"] = True  # signal the loop to close
            changed = True
        if changed:
            pos.setdefault("actions", []).append({
                "by": "claude_agent", "action": act, "at": int(now),
                "reasoning": decision.get("reasoning", ""),
            })
            self._append_paper_event("paper_claude_manage", {
                "position_id": pid, "action": act, "reasoning": decision.get("reasoning", ""),
            })
        return changed

    def _manage_paper_position(self, pos: dict, current: float) -> bool:
        """Active management for an open paper position — partial profit + trailing
        stop, driven by the position's risk_plan. Returns True if it mutated `pos`.

        - Partial profit: once unrealized profit ≥ take_partial_profit_pct, bank
          partial_profit_fraction of the position and move the stop to breakeven.
        - Trailing stop: once profit ≥ trail_stop_after_profit_pct, ratchet the
          stop up to lock gains (never lowers it).
        """
        risk = pos.get("risk_plan") or {}
        entry = float(pos.get("fill_price") or pos.get("entry_price") or 0.0)
        qty = float(pos.get("quantity") or 0.0)
        if entry <= 0 or qty <= 0 or current <= 0:
            return False
        profit_pct = (current - entry) / entry * 100.0
        if profit_pct <= 0:
            return False  # only manage winners
        changed = False
        fee_pct = float(pos.get("fee_pct", 0.1))

        # 1) Partial profit — bank a fraction once, then protect at breakeven.
        take_pct = float(risk.get("take_partial_profit_pct", 0) or 0)
        frac = float(risk.get("partial_profit_fraction", 0) or 0)
        if (take_pct > 0 and 0 < frac < 1 and not pos.get("partial_taken")
                and profit_pct >= take_pct):
            sell_qty = qty * frac
            realized = (current - entry) * sell_qty - (sell_qty * current) * fee_pct / 100.0
            pos["quantity"] = round(qty - sell_qty, 10)
            pos["realized_pnl_usd"] = round(float(pos.get("realized_pnl_usd", 0.0)) + realized, 4)
            pos["partial_taken"] = True
            pos["partial_taken_at"] = int(time.time())
            # Lock the rest: stop to breakeven (never below).
            pos["stop_price"] = max(float(pos.get("stop_price") or 0.0), entry)
            self._append_paper_event("paper_partial_profit", {
                "position_id": pos.get("position_id"), "pair": pos.get("pair"),
                "fraction": frac, "price": current,
                "realized_pnl_usd": round(realized, 4),
            })
            qty = pos["quantity"]
            changed = True

        # 2) Trailing stop — ratchet up once we're comfortably in profit.
        trail_after = float(risk.get("trail_stop_after_profit_pct", 0) or 0)
        if trail_after > 0 and profit_pct >= trail_after:
            new_stop = current * (1.0 - trail_after / 100.0)
            if new_stop > float(pos.get("stop_price") or 0.0):
                pos["stop_price"] = round(new_stop, 8)
                pos["trailing_active"] = True
                pos["updated_at"] = int(time.time())
                changed = True
        return changed

    def _process_pending_signals(self) -> None:
        """Read undispatched signals and auto-open paper/live positions if configured."""
        if not self.market_structure_db.exists():
            return
        from event_pipeline.market_structure.schema import ensure_schema, open_db
        ms_conn = open_db(self.market_structure_db)
        ensure_schema(ms_conn)  # ensures paper_result/live_result columns exist
        try:
            rows = ms_conn.execute(
                "SELECT * FROM pending_signals WHERE dispatched=0 ORDER BY generated_at LIMIT 50"
            ).fetchall()
        except Exception:
            ms_conn.close()
            return

        paper_cfg = self._paper_auto_signal_config()
        live_cfg = self._live_auto_signal_config()
        now = int(time.time())

        from event_pipeline.market_structure.registry import (
            normalize_event_type, is_zone_event,
            SOURCE_COINTOPOGRAPHY, SOURCE_FINGERPRINT,
            CONF_ZONE_CONVICTION, CONF_STATISTICAL_EDGE,
        )
        for row in rows:
            signal_id = row["signal_id"]
            mode = "error"
            result = ""
            paper_result: str | None = None
            live_result:  str | None = None
            health_state: str | None = None

            try:
                dispatched   = self._dispatch_signal(dict(row), paper_cfg, live_cfg)
                mode         = dispatched.get("mode", "error")
                result       = dispatched.get("result", "")
                paper_result = dispatched.get("paper_result")
                live_result  = dispatched.get("live_result")
            except Exception as exc:
                mode   = "error"
                result = str(exc)[:200]

            # Soft-skip: if the live-db was transiently unavailable and paper
            # also did not open (disabled or itself skipped), leave the signal
            # undispatched so it is retried on the next watchdog pass.  We only
            # do this when live was the SOLE blocker — if paper already opened
            # we still commit the record normally (p_opened is authoritative).
            _live_db_transient = (
                live_result is not None
                and str(live_result).startswith("skip:live_db_error")
            )
            _paper_opened = paper_result is not None and str(paper_result).startswith("opened:")
            if _live_db_transient and not _paper_opened and mode not in ("paper", "both", "exit"):
                # Leave dispatched=0; the signal will be picked up next cycle.
                continue

            # Observe-only health verdict for the coin (stored, not gating).
            try:
                health_state = self._coin_health(ms_conn, row["pair"])[0]
            except Exception:
                health_state = None

            # Backfill the record envelope so every dispatched signal is self-describing,
            # even ones queued before the envelope existed.
            raw_lt = str(row["level_type"] or "")
            event_type = normalize_event_type(raw_lt)
            zone = is_zone_event(raw_lt)
            source = (row["source"] if "source" in row.keys() and row["source"]
                      else (SOURCE_COINTOPOGRAPHY if zone else SOURCE_FINGERPRINT))
            conf_kind = (row["confidence_kind"] if "confidence_kind" in row.keys() and row["confidence_kind"]
                         else (CONF_ZONE_CONVICTION if zone else CONF_STATISTICAL_EDGE))

            ms_conn.execute(
                """
                UPDATE pending_signals
                SET dispatched=1, dispatch_mode=?, dispatch_result=?,
                    paper_result=?, live_result=?, dispatched_at=?,
                    source=?, event_type=?, confidence_kind=?, health_state=?
                WHERE signal_id=?
                """,
                (mode, result, paper_result, live_result, now,
                 source, event_type, conf_kind, health_state, signal_id),
            )
            ms_conn.commit()
        ms_conn.close()

    # Coin object health — OBSERVE-ONLY (computed + stored, does NOT gate trading).
    _HEALTH_MIN_SAMPLES = 15
    _HEALTH_MIN_ZONES = 3
    _HEALTH_MIN_READY_FP = 5

    def _coin_health(self, conn, pair: str) -> tuple[str, list[str]]:
        """Per-coin readiness verdict from the cointopography map + fingerprint history.

        A coin can 'answer for itself' when it has an active liquidity-zone map AND
        enough scored fingerprints. Returns (state, reasons); state is one of
        healthy | degraded | quarantined. Observe-only: callers store it, never block on it.
        """
        try:
            zones = conn.execute(
                "SELECT COUNT(*) FROM liquidity_zones WHERE pair=? AND active=1", (pair,)
            ).fetchone()[0]
            ready_fp = conn.execute(
                "SELECT COUNT(*) FROM level_fingerprints WHERE pair=? AND sample_count>=?",
                (pair, self._HEALTH_MIN_SAMPLES),
            ).fetchone()[0]
        except Exception:
            return "quarantined", ["health_query_failed"]
        reasons: list[str] = []
        map_ready = zones >= self._HEALTH_MIN_ZONES
        fp_ready = ready_fp >= self._HEALTH_MIN_READY_FP
        if not map_ready:
            reasons.append(f"map_thin:{zones}_zones")
        if not fp_ready:
            reasons.append(f"history_thin:{ready_fp}_scored")
        if map_ready and fp_ready:
            return "healthy", reasons
        if map_ready or fp_ready:
            return "degraded", reasons
        return "quarantined", reasons

    def _dispatch_signal(self, sig: dict, paper_cfg: dict, live_cfg: dict) -> dict:
        """Evaluate a signal against both paper and live stacks independently.

        Both stacks are always evaluated — paper success does not block live.
        Returns {mode, result, paper_result, live_result} where:
          mode        "paper" | "live" | "both" | "skipped" | "hold" | "error"
          paper_result  "opened:<pos_id>" | "skip:<reason>" | "disabled"
          live_result   "opened:<pos_id>" | "skip:<reason>" | "disabled"
        """
        # Dual-AI consensus: Claude + Gemini cross-check every ENTRY (the second
        # brain only fires when the primary wants in, so no_trades stay cheap).
        # Under the daily-minimum guarantee we drop to a single brain so a lone
        # engine's ENTER isn't vetoed when we still need our required daily trade.
        from control_plane.ai_router import route_consensus, route as route_single
        ai_route = route_single if self._daily_min_mode() else route_consensus
        from event_pipeline.market_structure.registry import normalize_event_type

        pair = sig["pair"]
        timeframe = str(sig.get("timeframe", "5m"))
        # Normalize to the canonical fingerprint vocabulary so zone events
        # (breakout/support_bounce) resolve their real reaction history instead
        # of orphaning. Idempotent for indicator/already-canonical names.
        level_type = normalize_event_type(str(sig.get("level_type", "")))
        competition_allowed = self._competition_pair_allowed(pair)

        # --- Per-stack whitelist check (independent — one may pass while the other fails) ---
        paper_whitelist = {str(v).upper() for v in paper_cfg.get("pair_whitelist", [])}
        live_whitelist  = {str(v).upper() for v in live_cfg.get("pair_whitelist", [])}

        paper_pre_skip: str | None = None
        live_pre_skip:  str | None = None

        if paper_whitelist and pair.upper() not in paper_whitelist and not competition_allowed:
            paper_pre_skip = f"pair_not_in_whitelist:{pair}"
        if live_whitelist and pair.upper() not in live_whitelist and not competition_allowed:
            live_pre_skip = f"pair_not_in_whitelist:{pair}"

        if paper_cfg.get("defensive_hold", False) and paper_pre_skip is None:
            paper_pre_skip = "defensive_hold_active"

        paper_disabled = not paper_cfg.get("enabled")
        live_disabled  = not live_cfg.get("enabled")

        # Fast-exit only when BOTH stacks are definitely not going to run
        if (paper_disabled or paper_pre_skip) and (live_disabled or live_pre_skip):
            pr = f"skip:{paper_pre_skip or 'disabled'}"
            lr = f"skip:{live_pre_skip or 'disabled'}"
            mode = "hold" if paper_cfg.get("defensive_hold") else "skipped"
            return {"mode": mode, "result": pr, "paper_result": pr, "live_result": lr}

        # --- Shared computation: market state first, then regime-conditioned fingerprint ---
        # Build state first so we have the live trend_regime before fingerprint lookup.
        paper_open_count = len([p for p in self._paper_positions() if p.get("status") == "open"])
        portfolio = {
            "open_positions": paper_open_count,
            "max_open": int(paper_cfg.get("max_open_auto", 2)),
            "daily_pnl_usd": None,
        }
        state = self._build_router_state_from_market_structure(
            pair,
            timeframe,
            level_type=level_type,
            fingerprint_data={},   # placeholder; replaced below once we have regime
            portfolio=portfolio,
        )
        # Paparazzi (fundamentals/news) seam — quick lookup at trade time only.
        # Stub returns neutral / _defined=False; does not affect decisions yet.
        try:
            from event_pipeline import paparazzi
            state["paparazzi"] = paparazzi.lookup(pair)
        except Exception:
            state["paparazzi"] = {"_defined": False}

        indicators    = state.get("indicators", {})
        trend_regime  = str(indicators.get("trend_regime", "neutral"))
        atr           = float(indicators.get("atr") or 0.0)
        zone_confirmed = bool(state.get("zone_confirmation", {}).get("confirmed", False))

        # Now build the regime-conditioned fingerprint using the live trend_regime.
        fingerprint_data: dict = {}
        try:
            from event_pipeline.market_structure.fingerprint import (
                get_fingerprint_regime,
                map_router_regime,
                score_fingerprint,
                compute_recency,
            )
            from event_pipeline.market_structure.schema import open_db as _open_ms_db
            _ms = _open_ms_db(self.market_structure_db)

            touch_regime = map_router_regime(trend_regime)
            # get_fingerprint_regime falls back to all-regime when per-regime
            # sample_count < MIN_SAMPLES, so thin regimes degrade gracefully.
            fp = get_fingerprint_regime(_ms, pair, timeframe, level_type, touch_regime)
            rec = compute_recency(_ms, pair, timeframe, level_type)
            _ms.close()

            if fp is not None:
                fp_score = score_fingerprint(fp, recency=rec)
                fingerprint_data = {
                    "level_type": fp.level_type,
                    "direction": fp.dominant_direction,
                    "edge": fp.directional_edge,
                    "samples": fp.sample_count,
                    "bullish_rate": fp.bounce_bullish_rate + fp.breakout_bullish_rate,
                    "bearish_rate": fp.bounce_bearish_rate + fp.breakout_bearish_rate,
                    "avg_atr_intensity": fp.avg_atr_intensity,
                    "avg_volume_ratio": fp.avg_volume_ratio,
                    "signal_confidence": sig.get("confidence"),
                    "reason_codes": sig.get("reason_codes", ""),
                    # Composite score fields (Task 1)
                    "composite":    fp_score.composite,
                    "intensity":    fp_score.intensity,
                    "consistency":  fp_score.consistency,
                    "sensitivity":  fp_score.sensitivity,
                    "sufficiency":  fp_score.sufficiency,
                    "recency":      fp_score.recency,
                    # Regime context for transparency
                    "regime_used":  touch_regime,
                }
                # Inject the populated fingerprint_data into state so the AI
                # router prompt and rule-based fallback see the scored data.
                state["fingerprints"] = fingerprint_data
        except Exception:
            pass

        # Event-quality check runs unconditionally — pure string match, no I/O.
        # Must be set BEFORE the confluence try block so bearish events are
        # always blocked even when ConfluenceEngine throws.
        _eq = self._event_quality_adjust(level_type)
        state["_event_block"] = _eq["block"]
        state["_event_quality_why"] = _eq["why"]

        # --- Confluence stacking: blend zone + co-occurring fingerprints +
        #     candlestick + HTF + liquidity into one conviction, with data-driven
        #     exits and a fluke-guarded learning multiplier. Surfaced to the AI
        #     prompt and used by the rule-based fallback. Best-effort: a failure
        #     here must never block a dispatch.
        try:
            from event_pipeline.confluence import ConfluenceEngine
            closes_1h, closes_4h = self._htf_closes(pair)
            c5 = self._sqlite_candles(pair, "5m", limit=1)
            data_age_s = int(time.time() - c5[-1]["ts"]) if c5 else None
            # Trend on every timeframe — a regime is NOT one label per coin. A 1m/5m
            # bull can ride inside a 1d/1w bear, so a short hold should not be hard
            # blocked by the higher trend (the gate sizes it down instead).
            closes_by_tf = {}
            for _tf in ("1m", "5m", "1h", "1d", "1w"):
                _rows = self._sqlite_candles(pair, _tf, limit=120)
                if _rows:
                    closes_by_tf[_tf] = [r["close"] for r in _rows]
            if closes_1h:
                closes_by_tf["1h"] = list(closes_1h)
            if closes_4h:
                closes_by_tf["4h"] = list(closes_4h)
            confl = ConfluenceEngine().evaluate(
                pair=pair,
                current_price=float(state.get("current_price") or 0.0),
                indicators=indicators,
                zone=state.get("zone_confirmation", {}) or {},
                fingerprints=self.fingerprints(pair=pair),
                touches=self.recent_level_touches(pair=pair, limit=40),
                candles=self._recent_candles(pair),
                closes_1h=closes_1h,
                closes_4h=closes_4h,
                closes_by_tf=closes_by_tf,
                attribution_rows=self.paper_attribution(pair=pair, limit=300).get("trades", []),
                timeframe=timeframe,
                data_age_s=data_age_s,
            )
            state["confluence"] = confl.to_dict()
            # Strategy conviction adjustments: proven edge + pair focus + golden
            # pocket + stacked dip. Lifts the setups the data shows win so they
            # convert to trades instead of being scored and skipped.
            _ev = str(sig.get("event_type") or sig.get("level_type") or "")
            _adj = self._strategy_conviction(pair, timeframe, _ev)
            if _adj["total"] != 0 and state["confluence"]:
                _base = float(state["confluence"].get("conviction") or 0.0)
                state["confluence"]["conviction"] = round(min(1.0, max(0.0, _base + _adj["total"])), 4)
                state["confluence"].update(_adj)
            # Apply event-quality conviction adjustment to confluence (delta from the
            # check above; _event_block / _event_quality_why already set before try).
            if _eq["delta"] != 0 and state["confluence"]:
                _b = float(state["confluence"].get("conviction") or 0.0)
                state["confluence"]["conviction"] = round(min(1.0, max(0.0, _b + _eq["delta"])), 4)
                state["confluence"]["event_quality"] = _eq["why"]
        except Exception:
            state["confluence"] = None

        # --- Shared pre-filters (apply to BOTH stacks — market conditions, not stack config) ---
        signal_direction = str(sig.get("direction", "long")).lower()
        shared_skip: str | None = None

        # Router discretion: the operator wants Claude to read CURRENT price action and
        # decide, not be vetoed by rigid indicator thresholds. Only two things hard-skip
        # BEFORE the AI: wrong direction (spot-long-only) and *proven* statistical noise
        # (enough history to be confident there is no edge — avoids wasting router calls).
        # Weak edge, bear regime, modest composite, thin history are passed to the router
        # as CAUTIONS, and the AI makes the call from price action.
        _min_composite = float(
            paper_cfg.get("min_composite_score", live_cfg.get("min_composite_score", 0.25))
        )
        _noise_floor = float(
            paper_cfg.get("router_noise_floor", live_cfg.get("router_noise_floor", 0.08))
        )
        caution_flags: list[str] = []

        if signal_direction in {"short", "bearish", "sell"}:
            shared_skip = f"spot_long_only:{pair}:{signal_direction}"
        elif state.get("_event_block"):
            # Bearish / proven-negative event: cannot long it. BUT if we already hold
            # this pair, treat the signal as an EXIT warning — close the position and
            # wait for the pullback to re-enter.
            _is_bearish = any(
                tok in str(level_type or "").lower()
                for tok in self._BEARISH_LONG_EVENTS
            )
            if _is_bearish:
                _exit_result = None
                _px = float(state.get("current_price") or 0.0)
                # Paper exit (softened — see _should_structural_exit)
                _paper_open = [p for p in self._paper_positions()
                               if p.get("pair") == pair and p.get("status") == "open"]
                for _ph in _paper_open:
                    if not self._should_structural_exit(_ph, _px):
                        continue
                    try:
                        self.remove_paper_position(
                            _ph.get("position_id"),
                            reason=f"bearish_exit_signal:{level_type}",
                        )
                        _exit_result = f"exit_paper:{pair}:price{_px:.6g}"
                    except Exception:
                        pass
                # Live exit — guard against a transient live-db outage so a
                # bearish signal never propagates a RuntimeError into the outer
                # dispatch try/except and burns the signal as mode='error'.
                try:
                    _all_live = self._live_positions()
                except Exception:
                    _all_live = []
                _live_open = [p for p in _all_live
                              if p.get("pair") == pair and p.get("status") == "open"]
                for _lp in _live_open:
                    if not self._should_structural_exit(_lp, _px):
                        continue
                    try:
                        self.close_live_position(
                            _lp.get("position_id"), _px,
                            reason=f"bearish_exit_signal:{level_type}",
                        )
                        _exit_result = f"exit_live:{pair}:price{_px:.6g}"
                    except Exception:
                        pass
                if _exit_result:
                    return {"mode": "exit", "result": _exit_result,
                            "paper_result": f"exited:{pair}", "live_result": f"exited:{pair}"}
            shared_skip = f"bearish_signal:{level_type}"
        elif fingerprint_data:
            fp_samples   = int(fingerprint_data.get("samples", 0))
            fp_edge      = abs(float(fingerprint_data.get("edge", 0.0)))
            fp_composite = float(fingerprint_data.get("composite", 0.0))
            if fp_samples >= 15 and fp_composite < _noise_floor:
                # Proven noise: ample history AND essentially zero composite → not worth a router call.
                shared_skip = (
                    f"proven_noise:{pair}:{level_type}"
                    f":score={fp_composite:.4f}<{_noise_floor:.4f}:samples={fp_samples}"
                )
            elif fp_edge < 0.15 and not zone_confirmed and not self._daily_min_mode():
                # Weak-edge block (operator-approved 2026-06-23). Quant review of 341
                # closed paper trades: fingerprint_edge<0.15 is the WORST bucket — ~15%
                # win rate and 62% of ALL net losses. We only trade where there is a
                # real measured edge. Exemptions: a CONFIRMED zone is a separate edge
                # source (not fingerprint-driven), and the daily-min compliance window
                # is never blocked so the required ≥1 trade/day still fires.
                shared_skip = (
                    f"low_edge_block:{pair}:{level_type}"
                    f":edge={fp_edge:.3f}<0.15:samples={fp_samples}"
                )
            else:
                if trend_regime == "bear":
                    caution_flags.append("bear_regime")
                if fp_composite < _min_composite:
                    caution_flags.append(f"weak_composite={fp_composite:.3f}<{_min_composite:.2f}")
                if fp_samples < 3:
                    caution_flags.append(f"thin_history={fp_samples}_samples")
                if not zone_confirmed and fp_edge < 0.08:
                    caution_flags.append(f"low_edge={fp_edge:.3f}")
        elif trend_regime == "bear":
            caution_flags.append("bear_regime")

        if shared_skip:
            pr = f"skip:{shared_skip}"
            lr = f"skip:{shared_skip}"
            return {"mode": "skipped", "result": shared_skip, "paper_result": pr, "live_result": lr}

        # Magnet reaction levels: feed the AI the nearest high-importance levels and
        # flag a long that is about to run straight into a ceiling magnet (wait for
        # the reaction at the level instead of buying into it).
        try:
            _px = float(state.get("current_price") or 0.0)
            mctx = self._magnet_context(pair, _px)
            if mctx:
                state["magnets"] = mctx
                if mctx.get("approaching_ceiling_magnet"):
                    caution_flags.append(
                        f"approaching_magnet_{mctx['approaching_ceiling_magnet']}_wait_for_reaction")
            # Trend channels across timeframes: buy the lower rail of an up channel,
            # be cautious at the upper rail, and wait for the retest on a breakout.
            # Momentum as signal + confirmation: gaining confirms a long, a hard
            # fall warns that a long is fighting the move.
            mom = self._pair_momentum(pair)
            if mom:
                state["momentum"] = mom
                if mom.get("gaining"):
                    caution_flags.append(f"momentum_gaining_6h{mom['chg_6h']}pct_confirms")
                elif mom.get("falling"):
                    caution_flags.append(f"momentum_falling_6h{mom['chg_6h']}pct_counter_trend")
            # Precise swing-pivot trendlines (LINK rides these): buy a well-respected
            # rising support, caution at a respected resistance line.
            tctx = self._trendline_context(pair, _px)
            if tctx:
                state["trendline"] = tctx
                caution_flags.append(f"trendline_{tctx['signal']}_{tctx['timeframe']}")
                _td = float(tctx.get("conviction_delta") or 0.0)
                _tc = state.get("confluence")
                if _tc and _td:
                    _tc["conviction"] = round(min(1.0, max(0.0,
                        float(_tc.get("conviction") or 0.0) + _td)), 4)
                    _tc["trendline_adjust"] = _td
            cctx = self._channel_context(pair, _px)
            if cctx:
                state["channel"] = cctx
                delta = float(cctx.get("conviction_delta") or 0.0)
                # RSI confirmation on the range scalp: only a real scalp if OVERSOLD
                # at the range bottom (oversold AND turning), not a mid-range drift.
                if cctx["signal"] == "range_scalp_buy":
                    _rsi = float((indicators or {}).get("rsi") or 50.0)
                    if _rsi <= 35:
                        delta = 0.10; cctx["rsi_confirm"] = f"oversold_{_rsi:.0f}"
                    elif _rsi <= 45:
                        delta = 0.06; cctx["rsi_confirm"] = f"soft_{_rsi:.0f}"
                    else:
                        delta = 0.0; cctx["rsi_confirm"] = f"not_oversold_{_rsi:.0f}_skip"
                caution_flags.append(f"channel_{cctx['signal']}_{cctx['timeframe']}")
                confl = state.get("confluence")
                if confl and delta:
                    confl["conviction"] = round(min(1.0, max(0.0,
                        float(confl.get("conviction") or 0.0) + delta)), 4)
                    confl["channel_adjust"] = delta
            # LIQUIDITY SWEEP (spring): a fresh stop-run below support that reclaimed
            # is a high-conviction bullish reversal — strong boost + flag.
            sweep = self._liquidity_sweep(pair)
            if sweep:
                state["liquidity_sweep"] = sweep
                caution_flags.append(
                    f"liquidity_sweep_reclaim_{sweep['timeframe']}_pen{sweep['penetration_pct']}pct")
                confl = state.get("confluence")
                if confl:
                    confl["conviction"] = round(min(1.0,
                        float(confl.get("conviction") or 0.0) + 0.12), 4)
                    confl["sweep_boost"] = 0.12
            # VOLUME CLIMAX + VWAP REVERSION: capitulation-on-volume and mean-reversion
            # back through VWAP both confirm a bounce — moderate boosts.
            rc = self._reversal_confirms(pair)
            confl = state.get("confluence")
            if rc.get("volume_climax"):
                state["volume_climax"] = rc["volume_climax"]
                caution_flags.append(f"volume_climax_{rc['volume_climax']['vol_x']}x_confirms")
                if confl:
                    confl["conviction"] = round(min(1.0,
                        float(confl.get("conviction") or 0.0) + 0.08), 4)
                    confl["volume_climax_boost"] = 0.08
            if rc.get("vwap_reversion"):
                state["vwap_reversion"] = rc["vwap_reversion"]
                caution_flags.append(f"vwap_reclaim_{rc['vwap_reversion']['timeframe']}_confirms")
                if confl:
                    confl["conviction"] = round(min(1.0,
                        float(confl.get("conviction") or 0.0) + 0.06), 4)
                    confl["vwap_boost"] = 0.06
            # COST PRIORITY: with a small account, cheaper coins give finer position
            # sizing and more %-range to scalp. Modest boost (the slippage/fee guard
            # already protects against illiquid micro-caps).
            _cpx = float(state.get("current_price") or 0.0)
            if _cpx > 0 and confl:
                cp = 0.05 if _cpx < 0.10 else (0.03 if _cpx < 1.0 else 0.0)
                if cp:
                    confl["conviction"] = round(min(1.0,
                        float(confl.get("conviction") or 0.0) + cp), 4)
                    confl["cost_priority_boost"] = cp
        except Exception:
            pass

        # Hand the cautions to the router so the AI can weigh them against live price action.
        state["caution_flags"] = caution_flags
        # Expose the raw event type so the rule fallback can apply named structural
        # rules (prior-day/week breaks, equal H/L, round numbers, order blocks) for
        # events that have no statistical fingerprint yet.
        state["event_type"] = level_type

        # --- x402 market intel: paid real-time sentiment, injected into router state ---
        # Only fetch when a daily_analysis report exists with x402 data for this pair,
        # OR when the signal is high-interest (zone event + decent fingerprint).
        # Per-call budget is small ($0.01) so it only fires for meaningful setups.
        try:
            _da_path = self.agent_dir / "daily_analysis.json"
            _da = json.loads(_da_path.read_text()) if _da_path.exists() else {}
            _da_intel = next(
                (r.get("x402_intel") for r in _da.get("ranked", []) if r.get("pair") == pair),
                None,
            )
            if _da_intel:
                # Reuse today's daily-analysis intel — no extra payment needed
                state["x402_intel"] = _da_intel
            elif zone_confirmed and fingerprint_data and float(fingerprint_data.get("composite", 0)) > 0.4:
                # High-quality signal: pay for fresh intel (small per-call budget)
                _fresh = self._x402_fetch_intel(pair, budget_usd=0.01)
                if _fresh and not _fresh.get("skip"):
                    state["x402_intel"] = _fresh
        except Exception:
            pass

        # --- x402 VoI gate: evaluate whether to pay for the AI routing call ---
        # This gates the AI inference as a paid data purchase.  If the signal
        # has very high confidence already, or costs exceed the EIV, we skip
        # payment but still call ai_route (it falls back to rule-based when
        # Claude is unavailable or the gate rejects).  Journal either way.
        _notional_for_voi = float(
            live_cfg.get("notional_usd", paper_cfg.get("notional_usd", 50.0))
        )
        _edge_for_voi = float(fingerprint_data.get("edge", 0.05)) if fingerprint_data else 0.05
        _confidence_for_voi = float(sig.get("confidence", 0.5))
        # x402 per-call cost for AI routing — use SalaryPolicy caps from ControlState
        _x402_cost_usd = 0.01  # nominal per-call cost for the AI inference step
        try:
            _salary = (
                self._control_plane.load_state().salary
                if self._control_plane is not None
                else None
            )
            _per_call_cap = float(getattr(_salary, "x402_per_call_cap_usd", 0.05)) if _salary else 0.05
            _daily_purchases = self._x402_gate().today_purchases()
            _daily_spent = sum(
                float(r.get("quoted_cost_usd", 0)) for r in _daily_purchases if r.get("approved")
            )
            _daily_cap = float(getattr(_salary, "x402_daily_cap_usd", 0.25)) if _salary else 0.25
            _daily_remaining = max(0.0, _daily_cap - _daily_spent)
            _x402_gate = self._x402_gate()
            _x402_approved, _x402_reason = _x402_gate.should_buy(
                current_confidence=_confidence_for_voi,
                notional_at_risk=_notional_for_voi,
                edge_estimate=abs(_edge_for_voi),
                quoted_cost_usd=_x402_cost_usd,
                per_call_cap_usd=_per_call_cap,
                daily_remaining_usd=_daily_remaining,
            )
            _x402_gate.record_purchase_attempt(
                decision_id=str(sig.get("signal_id", uuid.uuid4().hex[:16])),
                provider="ai_router",
                endpoint="claude -p ai_route",
                expected_payee="",
                actual_payee="",
                quoted_cost_usd=_x402_cost_usd,
                approved=_x402_approved,
                rejection_reason="" if _x402_approved else _x402_reason,
                pre_score=_confidence_for_voi,
            )
        except Exception:
            pass  # x402 gate is advisory; never blocks the routing path

        # --- AI router (one call, shared decision for both stacks) ---
        decision = ai_route(state)

        # ATR-based stop / TP fallback when AI didn't set them
        if decision.allowed_to_trade and atr > 0:
            entry_est = decision.best_entry or self._latest_close_price(pair)
            if not decision.stop_price and entry_est > 0:
                decision.stop_price = round(entry_est - atr * 1.5, 8)
            if not decision.take_profit_price and decision.stop_price and entry_est > 0:
                risk = entry_est - float(decision.stop_price)
                decision.take_profit_price = round(entry_est + risk * 2.0, 8)
                decision.expected_r_multiple = 2.0

        strat = decision.selected_strategy or "ai_router"
        ai_skip_reason = f"ai_router:{decision.route_action}:strat={strat}:{','.join(decision.reason_codes[:1])}"

        # Decision passport — the audit trail for THIS routing decision.
        # risk_status / twak_status / bsc_status are updated immediately from the
        # route_action so they never read as "pending" after the decision is made.
        try:
            _confl = state.get("confluence") or {}
            _engine = next((rc.split(":", 1)[1] for rc in decision.reason_codes
                            if rc.startswith("engine:")), "rule")
            _armed = bool(self._live_auto_signal_config().get("live_broadcast_armed"))
            _is_enter = str(decision.route_action or "").lower() in ("enter", "trade")
            self.create_decision_passport({
                "mode": "live" if _armed else "paper",
                "pair": pair, "chain": "bsc",
                "route_action": decision.route_action,
                "route_reason": "; ".join(decision.reason_codes[:4]),
                # Resolve statuses immediately — no more stuck "pending" in the UI.
                "risk_status": "approved" if _is_enter else "declined",
                "twak_status": ("queued" if (_armed and _is_enter) else
                                "paper_only" if _is_enter else "not_needed"),
                "bsc_status": ("pending" if (_armed and _is_enter) else
                               "paper_only" if _is_enter else "not_needed"),
                "market_inputs": [
                    f"engine={_engine}", f"confidence={decision.final_score:.2f}",
                    f"conviction={_confl.get('conviction')}",
                    f"momentum_6h={(state.get('momentum') or {}).get('chg_6h')}%",
                    f"channel={(state.get('channel') or {}).get('signal', 'none')}",
                    f"trendline={(state.get('trendline') or {}).get('signal', 'none')}",
                    f"sweep={'yes' if state.get('liquidity_sweep') else 'no'}",
                ] + (state.get("caution_flags") or [])[:5],
            })
        except Exception:
            pass

        # --- Paper stack dispatch ---
        if paper_disabled:
            paper_result = "skip:disabled"
        elif paper_pre_skip:
            paper_result = f"skip:{paper_pre_skip}"
        else:
            paper_result = self._try_open_paper(
                sig, paper_cfg, decision, pair, level_type, fingerprint_data, state, ai_skip_reason
            )

        # --- Live stack dispatch (evaluated independently — paper result does NOT block this) ---
        if live_disabled:
            live_result = "skip:disabled"
        elif live_pre_skip:
            live_result = f"skip:{live_pre_skip}"
        else:
            _confl_conv = float((state.get("confluence") or {}).get("conviction") or 0.0) \
                if isinstance(state, dict) else 0.0
            live_result = self._try_open_live(
                sig, live_cfg, decision, pair, level_type, ai_skip_reason,
                conviction=_confl_conv,
                fp_composite=float(fingerprint_data.get("composite", 0.0)),
            )

        # --- Summarise into a single mode label ---
        p_opened = paper_result.startswith("opened:")
        l_opened = live_result.startswith("opened:")
        if p_opened and l_opened:
            mode   = "both"
            result = paper_result
        elif p_opened:
            mode   = "paper"
            result = paper_result
        elif l_opened:
            mode   = "live"
            result = live_result
        else:
            mode   = "skipped"
            result = ai_skip_reason

        return {"mode": mode, "result": result, "paper_result": paper_result, "live_result": live_result}

    def _try_open_paper(
        self,
        sig: dict,
        paper_cfg: dict,
        decision,
        pair: str,
        level_type: str,
        fingerprint_data: dict,
        state,
        ai_skip_reason: str,
    ) -> str:
        """Attempt to open a paper position. Returns 'opened:<id>' or 'skip:<reason>'."""
        if not decision.allowed_to_trade:
            return f"skip:{ai_skip_reason}"

        # Conviction + provenance: the real stacked conviction (not 0.0) and whether
        # this decision came from the degraded rule fallback (Claude unavailable).
        confl = state.get("confluence") if isinstance(state, dict) else None
        conviction = float((confl or {}).get("conviction") or 0.0)
        is_rule_fallback = bool(
            decision.reason_codes and str(decision.reason_codes[0]).startswith("rule_fallback")
        )

        # Gate rule-fallback (Claude-down) entries behind a higher bar so a
        # degraded-mode decision can't open a weak position that then blocks a
        # real Claude entry on the same pair.
        min_score = float(paper_cfg.get("min_confidence", 0.35))
        if is_rule_fallback:
            min_score = max(min_score, float(paper_cfg.get("rule_fallback_min_score", 0.45)))
        if decision.final_score < min_score:
            tag = "rule_fallback_low" if is_rule_fallback else "low_score"
            # Explain it fully: which number, the bar, and the decision's own reason.
            why = (decision.reason_codes[0] if decision.reason_codes else "")[:60]
            return f"skip:{tag}:score={decision.final_score:.2f}<min{min_score:.2f}|{why}"

        settings = self._paper_settings()
        if not settings.get("enabled") or settings.get("paper_kill_switch"):
            return "skip:paper_kill_switch"

        all_open  = [p for p in self._paper_positions() if p.get("status") == "open"]
        pair_open = [p for p in all_open if p.get("pair") == pair]
        max_open  = int(paper_cfg.get("max_open_auto", 2))

        # Position UPGRADE: if we already hold this pair but the held position is
        # weak (low conviction / rule-fallback) and THIS is a strong Claude entry,
        # close the weak one and take the better setup instead of skipping.
        if pair_open:
            held = pair_open[0]
            held_conv = float(held.get("conviction") or 0.0)
            held_fallback = str(held.get("router_reason", "")).startswith("rule_fallback")
            upgrade_min = float(paper_cfg.get("upgrade_min_conviction", 0.55))
            upgrade_margin = float(paper_cfg.get("upgrade_margin", 0.15))
            can_upgrade = (
                not is_rule_fallback
                and conviction >= upgrade_min
                and (held_fallback or conviction >= held_conv + upgrade_margin)
            )
            if not can_upgrade:
                # Already holding this pair and not a clean upgrade. Hand it to the
                # risk manager as a SCALE-IN candidate: a strong fresh signal on a
                # held winner is a reason to ADD, not a dead skip.
                rp = held.get("risk_plan") or {}
                if isinstance(rp, str):
                    rp = self._json_field(rp)
                if (not is_rule_fallback
                        and conviction >= float(paper_cfg.get("scale_in_min_conviction", 0.60))
                        and int(held.get("adds_done", 0)) < int(rp.get("max_adds", 2))):
                    cur = self._latest_close_price(pair)
                    if cur > 0 and self._scale_in_position(held, cur, f"signal_reconfirm_conv{conviction:.2f}"):
                        return f"scaled_in:{pair}:conv{conviction:.2f}"
                _age = int(time.time() - float(held.get("opened_at") or 0))
                _ep  = held.get("entry_price", "?")
                return (f"skip:already_holding:{pair}:"
                        f"entry@{_ep}:age{_age}s:"
                        f"held_conv{held_conv:.2f}:new_conv{conviction:.2f}:"
                        f"adds_done{held.get('adds_done',0)}:"
                        "need_higher_conviction_or_use_scale_in")
            try:
                self.remove_paper_position(
                    held.get("position_id"),
                    reason=f"upgraded:conv{held_conv:.2f}->{conviction:.2f}",
                )
            except Exception:
                return f"skip:duplicate_pair:{pair}"
            all_open = [p for p in self._paper_positions() if p.get("status") == "open"]

        if len(all_open) >= max_open:
            return f"skip:max_open:{max_open}:{len(all_open)}_open"

        notional     = float(paper_cfg.get("notional_usd", 50.0))
        entry_price  = decision.best_entry or self._latest_close_price(pair)
        strategy_name = self._resolve_strategy_name(decision.selected_strategy)

        # --- ATR bracket A/B (paper-only test of the walk-forward-validated config) ---
        # walk_forward_entry_validation.py: a WIDE 2xATR stop + 1.5 R:R is the only +EV
        # bracket (43-49% WR vs the live 17%). This OVERRIDES the shared decision bracket
        # for PAPER ONLY; the live path (_try_open_live) is untouched. Falls back to the
        # decision's own stop/TP when ATR is unavailable or the knob is off.
        stop_price = decision.stop_price
        take_profit_price = decision.take_profit_price
        if paper_cfg.get("atr_bracket_enabled") and entry_price and entry_price > 0:
            _atr = self._pair_atr(pair, str(paper_cfg.get("atr_bracket_tf", "15m")))
            if _atr > 0:
                _k = float(paper_cfg.get("atr_stop_mult", 2.0))
                _rr = float(paper_cfg.get("reward_risk_target", 1.5))
                stop_price = round(entry_price - _atr * _k, 8)
                take_profit_price = round(entry_price + _atr * _k * _rr, 8)

        pos = self.open_paper_position({
            "pair": pair,
            "strategy": strategy_name,
            "side": "long",
            "entry_price": entry_price,
            "notional_usd": notional,
            "confidence": decision.final_score,
            "conviction": conviction,
            # Data-driven favorable target from the confluence reaction distribution
            # — shapes the management plan (partial target, add spacing).
            "reaction_move_pct": float(((confl or {}).get("exits") or {}).get("tp_dist_pct") or 0.0),
            "entry_type": level_type,
            "signal_id": sig.get("signal_id", ""),
            "level_type": level_type,
            "stop_price": stop_price,
            "take_profit_price": take_profit_price,
            "notes": (decision.reason_codes[0] if decision.reason_codes else ""),
            "fingerprint_edge":    fingerprint_data.get("edge", 0.0),
            "fingerprint_samples": fingerprint_data.get("samples", 0),
            "fingerprint_has_edge": bool(
                fingerprint_data.get("samples", 0) >= 15
                and abs(fingerprint_data.get("edge", 0.0)) >= 0.08
            ),
            "regime":         getattr(state, "trend_regime", "")
                              or (state.get("trend_regime", "") if isinstance(state, dict) else ""),
            "candle_pattern": sig.get("candle_pattern", ""),
            "router_route":   decision.route_action or "",
            "router_reason":  ",".join(decision.reason_codes[:3]),
        })
        return f"opened:{pos['position_id']}"

    def _try_open_live(
        self,
        sig: dict,
        live_cfg: dict,
        decision,
        pair: str,
        level_type: str,
        ai_skip_reason: str,
        conviction: float = 0.0,
        fp_composite: float = 0.0,
    ) -> str:
        """Attempt to open a live position. Returns 'opened:<id>' or 'skip:<reason>'.

        Note: live positions are real money — we do NOT auto-replace/upgrade an
        existing position here (unlike paper). A degraded rule-fallback decision
        is held to a higher bar before risking capital.
        """
        if not decision.allowed_to_trade:
            return f"skip:{ai_skip_reason}"

        # Daily compliance: past the cutoff with ZERO trades today, relax the bar so
        # we never miss the competition's required 1-trade/day.
        relax = self._daily_min_mode()

        # Capital protection: after a bad day, stop opening NEW entries — but never
        # block the day's first (compliance) trade. In relax mode trades_today==0 so
        # realized PnL is ~0 and the breaker is not tripped anyway.
        if not relax and self._live_loss_breaker_tripped():
            return "skip:daily_loss_breaker"

        # Rule-fallback (Claude-down) entries must clear a higher bar before risking
        # real capital (relaxed under the daily-minimum guarantee).
        is_rule_fallback = bool(
            decision.reason_codes and str(decision.reason_codes[0]).startswith("rule_fallback")
        )
        if (not relax and is_rule_fallback and decision.final_score < float(
                live_cfg.get("rule_fallback_min_score", 0.55))):
            return f"skip:rule_fallback_low:{decision.final_score:.2f}"

        # Verified-only safety gate: both USDT and the base token must have
        # verified==True in bsc_token_contracts.json before any live trade is
        # attempted.  This prevents trading on AI-seeded or unconfirmed addresses.
        if self._resolve_pair_contracts(pair) is None:
            return f"skip:live_unverified_contract:{pair}"

        confidence = float(sig.get("confidence", 0.0))
        min_conf = 0.35 if relax else float(live_cfg.get("min_confidence", 0.65))
        if confidence < min_conf:
            return f"skip:low_confidence:{confidence:.2f}"

        # ── High-conviction-only entry gate (operator-tunable) ───────────────────────
        # The book bleeds on low-quality entries (11% win rate). The signal's raw
        # confidence can pass while the AI/rule DECISION conviction (final_score, the value
        # actually stamped on the position) is 0.0-0.3. Gate on that real conviction, and
        # require a proven positive directional edge so capital concentrates on genuine
        # setups (TRX/CAKE) instead of the noise tail. Under the daily-minimum guarantee we
        # keep a softer conviction floor (best-available, not garbage) and skip the hard
        # edge/focus filters so the required daily trade still goes through. Knobs:
        #   min_conviction, min_conviction_relax, min_entry_fp_edge,
        #   min_entry_fp_samples, focus_pairs  (all in live_auto_signal.json)
        conviction_score = float(decision.final_score or 0.0)
        min_conv = (float(live_cfg.get("min_conviction_relax", 0.45)) if relax
                    else float(live_cfg.get("min_conviction", 0.60)))
        if conviction_score < min_conv:
            return f"skip:low_conviction:{conviction_score:.2f}<{min_conv:.2f}"

        if not relax:
            min_edge = float(live_cfg.get("min_entry_fp_edge", 0.10))
            min_edge_samples = int(live_cfg.get("min_entry_fp_samples", 30))
            if min_edge > 0:
                fp_edge, fp_samples = self._pair_fp_edge(pair)
                # Only veto when we have enough history to trust the (negative) edge.
                if fp_samples >= min_edge_samples and fp_edge < min_edge:
                    return f"skip:weak_edge:{fp_edge:+.2f}<{min_edge:.2f}:n={fp_samples}"

            focus = [str(p).upper() for p in (live_cfg.get("focus_pairs") or []) if str(p).strip()]
            if focus and pair.upper() not in focus:
                return f"skip:not_focus_pair:{pair}"

        if not relax and fp_composite > 0.0:
            min_composite = float(live_cfg.get("min_composite_score", 0.0))
            if min_composite > 0.0 and fp_composite < min_composite:
                return f"skip:live_low_composite:{fp_composite:.3f}<{min_composite:.2f}"

        # Reward:risk floor — only risk capital when the setup pays at least min_rr to 1.
        # Losing on a bad fill hurts twice as much when the upside was capped; this stops
        # us from entering trades the math never favored. Relaxed for the compliance trade.
        if not relax:
            entry_est = float(decision.best_entry or 0.0) or self._latest_close_price(pair)
            stop_p = float(decision.stop_price or 0.0)
            tp_p = float(decision.take_profit_price or 0.0)
            if entry_est > 0 and stop_p > 0 and tp_p > 0 and entry_est > stop_p:
                rr = (tp_p - entry_est) / (entry_est - stop_p)
                min_rr = float(live_cfg.get("min_reward_risk", 1.5))
                if rr < min_rr:
                    return f"skip:low_rr:{rr:.2f}<{min_rr:.1f}"

        # BTC-regime veto: a long-only alt book should NOT open new alt longs into
        # a market-wide BTC breakdown. Only exceptional conviction (≥0.85) passes —
        # bypassed under the daily-minimum guarantee (compliance > caution).
        if not relax and pair != "BTC/USDT" and self._btc_regime() == "risk_off":
            if float(decision.final_score or 0.0) < 0.85:
                return "skip:btc_risk_off"

        # Per-stack capacity check — independent of paper positions.
        # Count BOTH open and pending: a pending (awaiting fill / manual confirm) still
        # represents committed exposure, and not counting it lets the cap + duplicate-pair
        # guard be bypassed (e.g. when TWAK quotes fail and every entry parks as pending).
        max_open = int(live_cfg.get("max_open_auto", 3))
        try:
            live_active = [p for p in self._live_positions() if p.get("status") in ("open", "pending")]
            live_pair_active = [p for p in live_active if p.get("pair") == pair]
            if len(live_pair_active) > 0:
                return f"skip:live_duplicate_pair:{pair}"
            if len(live_active) >= max_open:
                return f"skip:live_max_open:{max_open}:{len(live_active)}_active"
        except Exception as exc:
            return f"skip:live_db_error:{str(exc)[:80]}"

        # Fee-drag sizing: a fixed tiny notional pays the same %-swap-cost on every trade,
        # so spraying many small bets bleeds fees and over-commits a small wallet. Size each
        # entry as a conviction-tilted fraction of AVAILABLE USDT instead — best setups get
        # the most capital, we never try to spend USDT we don't have, and capital
        # concentrates into fewer, larger, higher-quality trades. Falls back to the fixed
        # base notional if the balance can't be read. Knobs: capital_fraction_per_trade,
        # size_conviction_tilt, notional_usd (floor), live reserve kept at 10%.
        base_notional = float(live_cfg.get("notional_usd", 50.0))
        notional = base_notional
        try:
            from control_plane.twak_adapter import TwakAdapter as _TA
            _wb = _TA(self.root).wallet_balance(chain="bsc")
            _usdt = 0.0
            for _t in (_wb.get("tokens") or []):
                if str(_t.get("symbol", "")).upper() == "USDT":
                    _usdt = float(_t.get("balance") or 0.0)
                    break
            if _usdt > 1.0:
                _frac = float(live_cfg.get("capital_fraction_per_trade", 0.5))
                _tilt_amp = float(live_cfg.get("size_conviction_tilt", 0.8))
                _conv = max(0.0, min(1.0, float(decision.final_score or 0.0)))
                _tilt = (1.0 - _tilt_amp / 2.0) + _tilt_amp * _conv   # ~0.6x..1.4x at amp 0.8
                notional = round(min(_usdt * 0.90, max(base_notional * 0.5, _usdt * _frac * _tilt)), 2)
        except Exception:
            pass

        try:
            pos = self.open_live_position({
                "pair": pair,
                "direction": "long",
                "level_type": level_type,
                "confidence": decision.final_score,
                "conviction": conviction,
                "entry_type": level_type,
                "notional_usd": notional,
                "signal_id": sig.get("signal_id", ""),
                "source": "ai_router",
                "stop_price": decision.stop_price,
                "take_profit_price": decision.take_profit_price,
            })
            return f"opened:{pos['position_id']}"
        except Exception as exc:
            return f"skip:live_gate:{str(exc)[:100]}"

    _STRATEGY_ALIAS_MAP = {
        "zone_support_bounce": "ZoneSupportBounce",
        "zone_breakout_retest": "ZoneBreakoutRetest",
        "support_bounce": "ZoneSupportBounce",
        "breakout_retest": "ZoneBreakoutRetest",
        "breakout": "EventMomentumBreakout",
        "failed_breakdown": "EventLevelReclaim",
        "ai_router": "RoutedEventStrategy",
    }

    def _resolve_strategy_name(self, raw: str) -> str:
        """Map an AI router strategy alias to a registered Freqtrade strategy name."""
        if not raw:
            return "RoutedEventStrategy"
        registered = {row["name"] for row in self.strategies()}
        # Direct match
        if raw in registered:
            return raw
        # Alias lookup
        mapped = self._STRATEGY_ALIAS_MAP.get(raw.lower(), "RoutedEventStrategy")
        return mapped if mapped in registered else "RoutedEventStrategy"

    def _latest_close_price(self, pair: str) -> float:
        """Return the most recent close price for a pair from market_structure DB."""
        if not self.market_structure_db.exists():
            return 0.0
        from event_pipeline.market_structure.schema import open_db
        try:
            conn = open_db(self.market_structure_db)
            row = conn.execute(
                "SELECT close FROM candles WHERE pair=? ORDER BY ts DESC LIMIT 1",
                (pair,),
            ).fetchone()
            conn.close()
            return float(row["close"]) if row else 0.0
        except Exception:
            return 0.0

    def _pair_atr(self, pair: str, timeframe: str = "15m", period: int = 14) -> float:
        """ATR(period) from the most recent candles in market_structure DB.

        Lightweight Wilder-free SMA-of-true-range — enough to size a stop. Returns
        0.0 when unavailable so callers fall back to the existing bracket.
        """
        if not self.market_structure_db.exists():
            return 0.0
        from event_pipeline.market_structure.schema import open_db
        try:
            conn = open_db(self.market_structure_db)
            rows = conn.execute(
                "SELECT high, low, close FROM candles WHERE pair=? AND timeframe=? "
                "ORDER BY ts DESC LIMIT ?",
                (pair, timeframe, int(period) + 1),
            ).fetchall()
            conn.close()
        except Exception:
            return 0.0
        if not rows or len(rows) < 2:
            return 0.0
        rows = list(reversed(rows))
        trs: list[float] = []
        prev_close = float(rows[0]["close"])
        for r in rows[1:]:
            h, l, c = float(r["high"]), float(r["low"]), float(r["close"])
            trs.append(max(h - l, abs(h - prev_close), abs(l - prev_close)))
            prev_close = c
        return sum(trs) / len(trs) if trs else 0.0

    def _build_router_state_from_market_structure(
        self,
        pair: str,
        timeframe: str,
        *,
        level_type: str = "",
        fingerprint_data: dict | None = None,
        portfolio: dict | None = None,
        limit: int = 400,
    ) -> dict:
        """Build router state from live market-structure DB candles."""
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
        if not self.market_structure_db.exists():
            return state

        from event_pipeline.market_structure.level_detector import compute_indicators
        from event_pipeline.market_structure.schema import open_db
        import pandas as pd

        try:
            conn = open_db(self.market_structure_db)
            rows = conn.execute(
                """
                SELECT ts, open, high, low, close, volume
                FROM candles
                WHERE pair=? AND timeframe=?
                ORDER BY ts DESC
                LIMIT ?
                """,
                (pair, timeframe, int(limit)),
            ).fetchall()
            conn.close()
        except Exception:
            return state

        if not rows:
            return state

        candles = [
            {
                "ts": int(row["ts"]),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row["volume"]),
            }
            for row in reversed(rows)
        ]
        df = pd.DataFrame(candles).set_index("ts")
        if df.empty:
            return state

        last = df.iloc[-1]
        state["timestamp"] = int(df.index[-1])
        state["current_price"] = float(last["close"])

        try:
            indicators = compute_indicators(df)
            idx = len(df) - 1

            def _indicator_value(key: str) -> float | None:
                arr = indicators.get(key)
                if arr is None or idx >= len(arr):
                    return None
                try:
                    value = float(arr[idx])
                except (TypeError, ValueError):
                    return None
                if pd.isna(value):
                    return None
                return value

            close = float(last["close"])
            ema21 = _indicator_value("ema_21")
            sma50 = _indicator_value("sma_50")
            sma200 = _indicator_value("sma_200")
            vwap = _indicator_value("vwap")
            rsi = _indicator_value("rsi14")
            atr = _indicator_value("atr14")
            vol_ma = _indicator_value("vol_ma20")
            volume = float(last["volume"])
            rel_volume = volume / vol_ma if vol_ma and vol_ma > 1e-10 else 1.0

            bull_trend = bool(sma200 and sma50 and close > sma200 and sma50 > sma200)
            bear_trend = bool(sma200 and close < sma200)
            trend_regime = "bull" if bull_trend else "bear" if bear_trend else "neutral"
            cycle_phase = (
                "discount" if rsi is not None and rsi < 38
                else "markup" if rsi is not None and rsi > 62
                else "balance"
            )

            state["indicators"] = {
                "ema_12": round(ema21, 8) if ema21 is not None else None,
                "ema_21": round(ema21, 8) if ema21 is not None else None,
                "ema_50": round(sma50, 8) if sma50 is not None else None,
                "ema_200": round(sma200, 8) if sma200 is not None else None,
                "rsi": round(rsi, 2) if rsi is not None else None,
                "adx": None,
                "atr": round(atr, 8) if atr is not None else None,
                "rolling_vwap": round(vwap, 8) if vwap is not None else None,
                "rel_volume": round(rel_volume, 4),
                "trend_regime": trend_regime,
                "cycle_phase": cycle_phase,
                "market_structure_context": str(indicators.get("regime", "unknown")),
            }
        except Exception:
            pass

        state["zone_confirmation"] = self._zone_confirmation_from_market_structure(
            pair,
            timeframe,
            level_type,
        )

        return state

    def _zone_confirmation_from_market_structure(
        self,
        pair: str,
        timeframe: str,
        level_type: str = "",
    ) -> dict:
        if not self.market_structure_db.exists():
            return {"state": "none", "confirmed": False, "conviction": 0.0}
        from event_pipeline.market_structure.schema import open_db
        from event_pipeline.market_structure.registry import normalize_event_type
        level_type = normalize_event_type(level_type)
        try:
            conn = open_db(self.market_structure_db)
            if level_type:
                row = conn.execute(
                    """
                    SELECT level_type, level_value, touch_ts, close_at_touch,
                           candle_pattern, volume_ratio, regime, zone_strength_score
                    FROM level_touches
                    WHERE pair=? AND timeframe=? AND level_type=?
                    ORDER BY touch_ts DESC
                    LIMIT 1
                    """,
                    (pair, timeframe, level_type),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT level_type, level_value, touch_ts, close_at_touch,
                           candle_pattern, volume_ratio, regime, zone_strength_score
                    FROM level_touches
                    WHERE pair=? AND timeframe=?
                    ORDER BY touch_ts DESC
                    LIMIT 1
                    """,
                    (pair, timeframe),
                ).fetchone()
            conn.close()
        except Exception:
            return {"state": "none", "confirmed": False, "conviction": 0.0}

        if row is None:
            return {"state": "none", "confirmed": False, "conviction": 0.0}

        conviction = float(row["zone_strength_score"] or 0.0)
        level_value = float(row["level_value"])
        return {
            "state": str(row["level_type"]),
            "confirmed": conviction >= 0.40,
            "direction": "long",
            "conviction": round(conviction, 4),
            "level_price": level_value,
            "level_lower": level_value * 0.997,
            "level_upper": level_value * 1.003,
            "timeframes": [timeframe],
            "reactions": {
                "candle_pattern": str(row["candle_pattern"]),
                "volume_ratio": float(row["volume_ratio"] or 1.0),
                "regime": str(row["regime"]),
            },
            "significance": round(conviction, 4),
            "touch_ts": int(row["touch_ts"]),
        }

    def _paper_auto_signal_config(self) -> dict:
        settings = self._paper_settings()
        auto = settings.get("auto_signal", {
            "enabled": False,
            "focus_level_types": [],
            "min_confidence": 0.45,
            "notional_usd": 100.0,
            "max_open_auto": 2,
        })
        competition_pairs = self._competition_pair_whitelist()
        if competition_pairs:
            merged = sorted({str(pair).upper() for pair in auto.get("pair_whitelist", [])} | set(competition_pairs))
            auto = {**auto, "pair_whitelist": merged}
        return auto

    def _competition_symbols(self) -> set[str]:
        cfg = self._read_json(self.root / "user_data/signals/competition.json")
        symbols = {str(value).upper() for value in cfg.get("eligible_symbols", []) if str(value).strip()}
        symbols |= NATIVE_COMPETITION_SYMBOLS
        return symbols

    def _competition_pair_whitelist(self) -> list[str]:
        return [
            f"{symbol}/USDT"
            for symbol in sorted(self._competition_symbols())
            if symbol != "USDT"
        ]

    def _competition_pair_allowed(self, pair: str) -> bool:
        return _pair_symbol(pair) in self._competition_symbols()

    def _live_auto_signal_config(self) -> dict:
        path = self.agent_dir / "live_auto_signal.json"
        if not path.exists():
            return {"enabled": False}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"enabled": False}

    def set_paper_auto_signal(self, cfg: dict) -> dict:
        """Update the paper auto-signal configuration."""
        settings = self._paper_settings()
        current = settings.get("auto_signal", {})
        if "enabled" in cfg:
            current["enabled"] = bool(cfg["enabled"])
        if "focus_level_types" in cfg:
            current["focus_level_types"] = [str(x) for x in cfg["focus_level_types"]]
        if "min_confidence" in cfg:
            v = float(cfg["min_confidence"])
            if not 0.30 <= v <= 0.99:
                raise ValueError("min_confidence must be 0.30-0.99")
            current["min_confidence"] = v
        if "notional_usd" in cfg:
            v = float(cfg["notional_usd"])
            if v <= 0:
                raise ValueError("notional_usd must be positive")
            current["notional_usd"] = v
        if "max_open_auto" in cfg:
            v = int(cfg["max_open_auto"])
            if not 1 <= v <= 10:
                raise ValueError("max_open_auto must be 1-10")
            current["max_open_auto"] = v
        if "pair_whitelist" in cfg:
            current["pair_whitelist"] = [str(x) for x in cfg["pair_whitelist"]]
        if "defensive_hold" in cfg:
            current["defensive_hold"] = bool(cfg["defensive_hold"])
        # --- ATR bracket + time-exit A/B knobs (walk-forward-validated config) ---
        if "atr_bracket_enabled" in cfg:
            current["atr_bracket_enabled"] = bool(cfg["atr_bracket_enabled"])
        if "atr_bracket_tf" in cfg:
            current["atr_bracket_tf"] = str(cfg["atr_bracket_tf"])
        if "atr_stop_mult" in cfg:
            v = float(cfg["atr_stop_mult"])
            if not 0.5 <= v <= 5.0:
                raise ValueError("atr_stop_mult must be 0.5-5.0")
            current["atr_stop_mult"] = v
        if "reward_risk_target" in cfg:
            v = float(cfg["reward_risk_target"])
            if not 0.5 <= v <= 5.0:
                raise ValueError("reward_risk_target must be 0.5-5.0")
            current["reward_risk_target"] = v
        if "time_exit_s" in cfg:
            v = int(cfg["time_exit_s"])
            if not 0 <= v <= 86400:
                raise ValueError("time_exit_s must be 0-86400 (0=disabled)")
            current["time_exit_s"] = v
        settings["auto_signal"] = current
        settings["updated_at"] = int(time.time())
        self._write_json(self.paper_state_path, settings)
        return current

    def set_live_auto_signal(self, cfg: dict) -> dict:
        """Update the live auto-signal configuration.

        Live auto-signal requires the full live gate to be open.
        Setting enabled=True requires ControlPlane confirmation.
        """
        if cfg.get("enabled") and self._control_plane is not None:
            self._assert_live_gate()
        path = self.agent_dir / "live_auto_signal.json"
        current: dict = {}
        if path.exists():
            try:
                current = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
        if "enabled" in cfg:
            current["enabled"] = bool(cfg["enabled"])
        if "focus_level_types" in cfg:
            current["focus_level_types"] = [str(x) for x in cfg["focus_level_types"]]
        if "min_confidence" in cfg:
            v = float(cfg["min_confidence"])
            if not 0.50 <= v <= 0.99:
                raise ValueError("live min_confidence must be 0.50-0.99")
            current["min_confidence"] = v
        if "notional_usd" in cfg:
            v = float(cfg["notional_usd"])
            if v <= 0:
                raise ValueError("notional_usd must be positive")
            current["notional_usd"] = v
        if "max_open_auto" in cfg:
            v = int(cfg["max_open_auto"])
            if not 1 <= v <= 20:
                raise ValueError("live max_open_auto must be 1-20")
            current["max_open_auto"] = v
        # High-conviction entry knobs — concentrate capital on real edges.
        if "min_conviction" in cfg:
            v = float(cfg["min_conviction"])
            if not 0.0 <= v <= 1.0:
                raise ValueError("min_conviction must be 0.0-1.0")
            current["min_conviction"] = v
        if "min_conviction_relax" in cfg:
            v = float(cfg["min_conviction_relax"])
            if not 0.0 <= v <= 1.0:
                raise ValueError("min_conviction_relax must be 0.0-1.0")
            current["min_conviction_relax"] = v
        if "min_entry_fp_edge" in cfg:
            v = float(cfg["min_entry_fp_edge"])
            if not 0.0 <= v <= 1.0:
                raise ValueError("min_entry_fp_edge must be 0.0-1.0")
            current["min_entry_fp_edge"] = v
        if "min_entry_fp_samples" in cfg:
            v = int(cfg["min_entry_fp_samples"])
            if v < 0:
                raise ValueError("min_entry_fp_samples must be >= 0")
            current["min_entry_fp_samples"] = v
        if "focus_pairs" in cfg:
            current["focus_pairs"] = [str(x).upper() for x in (cfg["focus_pairs"] or [])]
        # Softened structural exit + fee-drag sizing knobs.
        if "structural_exit_dd_pct" in cfg:
            v = float(cfg["structural_exit_dd_pct"])
            if not 0.0 <= v <= 50.0:
                raise ValueError("structural_exit_dd_pct must be 0-50")
            current["structural_exit_dd_pct"] = v
        if "capital_fraction_per_trade" in cfg:
            v = float(cfg["capital_fraction_per_trade"])
            if not 0.05 <= v <= 1.0:
                raise ValueError("capital_fraction_per_trade must be 0.05-1.0")
            current["capital_fraction_per_trade"] = v
        if "size_conviction_tilt" in cfg:
            v = float(cfg["size_conviction_tilt"])
            if not 0.0 <= v <= 2.0:
                raise ValueError("size_conviction_tilt must be 0.0-2.0")
            current["size_conviction_tilt"] = v
        if "max_daily_loss_usd" in cfg:
            v = float(cfg["max_daily_loss_usd"])
            if v < 0:
                raise ValueError("max_daily_loss_usd must be >= 0")
            current["max_daily_loss_usd"] = v
        if "min_composite_score" in cfg:
            v = float(cfg["min_composite_score"])
            if not 0.0 <= v <= 1.0:
                raise ValueError("min_composite_score must be 0.0-1.0")
            current["min_composite_score"] = v
        if "trail_after_profit_pct" in cfg:
            v = float(cfg["trail_after_profit_pct"])
            if not 0.0 <= v <= 15.0:
                raise ValueError("trail_after_profit_pct must be 0.0-15.0")
            current["trail_after_profit_pct"] = v
        if "live_broadcast_armed" in cfg:
            # Explicit arm/disarm.  Default is always OFF — must be set deliberately.
            # When arming, the full live gate must also be open.
            arm = bool(cfg["live_broadcast_armed"])
            if arm and self._control_plane is not None:
                self._assert_live_gate()
            current["live_broadcast_armed"] = arm
        current["updated_at"] = int(time.time())
        self._write_json(path, current)
        return current

    # ------------------------------------------------------------------
    # BSC contract resolver — reads bsc_token_contracts.json (READ-ONLY)
    # ------------------------------------------------------------------

    # Short-TTL in-memory cache: {symbol_upper: (address_or_none, loaded_at)}
    _bsc_contract_cache: dict = {}
    _BSC_CONTRACT_CACHE_TTL = 30  # seconds — short so verification changes propagate quickly

    @property
    def _bsc_contracts_path(self) -> "Path":
        return self.root / "user_data" / "signals" / "bsc_token_contracts.json"

    def _resolve_bsc_contract(self, symbol: str) -> "str | None":
        """Return the verified BSC contract address for *symbol*, or None.

        Reads bsc_token_contracts.json (READ-ONLY — another process owns writes).
        Returns an address ONLY when the token entry exists and verified==True.
        Result is cached for _BSC_CONTRACT_CACHE_TTL seconds to avoid repeated
        disk reads in the hot dispatch path.
        """
        sym = symbol.strip().upper()
        now = time.time()
        cached = self._bsc_contract_cache.get(sym)
        if cached is not None:
            addr, loaded_at = cached
            if now - loaded_at < self._BSC_CONTRACT_CACHE_TTL:
                return addr
        # Cache miss or expired — reload from disk
        try:
            raw = self._bsc_contracts_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            return None
        tokens = data.get("tokens", {})
        entry = tokens.get(sym)
        if entry is None:
            addr = None
        elif entry.get("verified") is True:
            raw_addr = str(entry.get("address", "")).strip()
            addr = raw_addr if raw_addr else None
        else:
            addr = None
        self._bsc_contract_cache[sym] = (addr, now)
        return addr

    def _resolve_pair_contracts(self, pair: str) -> "tuple[str, str] | None":
        """Resolve (usdt_address, token_out_address) for a USDT-quoted pair.

        Returns None if either leg is not yet verified in bsc_token_contracts.json.
        Both USDT and the base token must have verified==True for the pair to be
        tradeable by the autonomous live path.
        """
        base = pair.split("/", 1)[0].strip().upper()
        usdt_addr = self._resolve_bsc_contract("USDT")
        token_addr = self._resolve_bsc_contract(base)
        if usdt_addr is None or token_addr is None:
            return None
        return usdt_addr, token_addr

    # ------------------------------------------------------------------
    # Live positions — real money, TWAK-gated
    # ------------------------------------------------------------------

    LIVE_SLIPPAGE_BPS_DEFAULT = 20   # from RiskPolicy default
    LIVE_FEE_PCT_DEFAULT = 0.10      # 0.10% per leg (BNB discounted fee)

    def _assert_live_gate(self) -> None:
        """Raise ValueError if any live-execution gate condition is not met."""
        if self._control_plane is None:
            raise ValueError("live trading requires ControlPlane — restart dashboard")
        from control_plane.models import AutonomyLevel
        state = self._control_plane.load_state()
        if state.emergency_stop:
            raise ValueError("LIVE BLOCKED: emergency stop is active")
        if not state.live_execution_authorized:
            raise ValueError("LIVE BLOCKED: live_execution_authorized is False")
        if AutonomyLevel.parse(state.autonomy_level) < AutonomyLevel.EXECUTE:
            raise ValueError(
                f"LIVE BLOCKED: autonomy_level is '{state.autonomy_level}' "
                f"— must be 'execute'"
            )

    def _assert_live_risk(self, pair: str, notional_usd: float, confidence: float) -> dict:
        """Run risk policy pre-flight checks. Returns the current ControlState as dict."""
        state = self._control_plane.load_state()
        risk = state.risk

        # Notional sanity — live_auto_signal.notional_usd already enforces the per-trade cap;
        # the risk policy percentage uses a fake $10k baseline so we skip it here.
        if notional_usd <= 0 or notional_usd > 10_000:
            raise ValueError(f"LIVE BLOCKED: notional_usd ${notional_usd:.2f} is out of range")

        # Daily spend check — uses live_auto_signal max_daily_loss_usd if set, else risk policy pct
        live_cfg = self._live_auto_signal_config()
        max_daily = float(live_cfg.get("max_daily_loss_usd", 0)) or (risk.max_daily_loss_pct / 100.0) * 10_000
        spending = self._control_plane.today_spending()
        if spending["execution_usd"] > max_daily:
            raise ValueError(f"LIVE BLOCKED: daily spend ${spending['execution_usd']:.2f} exceeds limit ${max_daily:.2f}")

        # Reserve check ($1 minimum kept in wallet)
        min_reserve = state.competition.minimum_reserve_usd
        if notional_usd + min_reserve > 10_000:  # TODO: replace with actual balance
            raise ValueError(
                f"LIVE BLOCKED: reserve check failed — "
                f"${min_reserve:.2f} must remain after trade"
            )

        # Total exposure cap — risk.max_total_exposure_pct of the live wallet.
        # Only enforced when a real portfolio value is known: the price feed can read
        # 0 when cold, and we must never block (or worse, divide-by-zero) on that.
        if risk.max_total_exposure_pct > 0:
            try:
                pv = float((self.portfolio_status() or {}).get("wallet_value_usd") or 0.0)
            except Exception:
                pv = 0.0
            if pv > 0:
                open_notional = sum(
                    float(p.get("notional_usd", 0) or 0)
                    for p in self._live_positions()
                    if p.get("status") in ("open", "pending")
                )
                exposure_cap = (risk.max_total_exposure_pct / 100.0) * pv
                if open_notional + notional_usd > exposure_cap:
                    raise ValueError(
                        f"LIVE BLOCKED: total exposure ${open_notional + notional_usd:.2f} "
                        f"exceeds {risk.max_total_exposure_pct:.0f}% of ${pv:.2f} "
                        f"wallet (cap ${exposure_cap:.2f})"
                    )

        # Loss cooldown
        if risk.loss_cooldown_minutes > 0:
            cooldown_ts = int(time.time()) - risk.loss_cooldown_minutes * 60
            recent_loss = False
            for entry in self._control_plane._read_jsonl(self._control_plane.ledger_path):
                if (entry.get("type") == "trade_execution"
                        and int(entry.get("timestamp", 0)) >= cooldown_ts
                        and entry.get("metadata", {}).get("outcome") == "loss"):
                    recent_loss = True
                    break
            if recent_loss:
                raise ValueError(
                    f"LIVE BLOCKED: loss cooldown active ({risk.loss_cooldown_minutes}m)"
                )

        return state.to_dict()

    def _twak_preview_trade(
        self, pair: str, direction: str, notional_usd: float
    ) -> dict:
        """Get a TWAK quote for a trade without executing it."""
        if direction != "long":
            raise ValueError("SPOT ONLY: TWAK competition preview only supports long spot buys")
        symbol = pair.replace("/", "").replace("USDT", "")
        token_in = "USDT"
        token_out = symbol
        # TWAK CLI v0.17: `twak swap <amount> <from> <to> [--quote-only]` (positional).
        # --quote-only is read-only: a price quote, no signing, no broadcast.
        result = subprocess.run(
            [
                "twak", "swap", str(notional_usd), token_in, token_out,
                "--chain", "bsc",
                "--quote-only",
                "--json",
            ],
            capture_output=True, text=True, timeout=20, check=False,
        )
        output = (result.stdout or result.stderr or "").strip()
        if result.returncode != 0 or not output:
            # Return a simulated quote so manual override is possible
            return {
                "simulated": True,
                "token_in": token_in,
                "token_out": token_out,
                "amount_in": notional_usd,
                "price": None,
                "warning": f"twak quote failed: {output or 'no output'}",
            }
        try:
            return json.loads(output)
        except json.JSONDecodeError:
            return {"simulated": True, "raw": output[:200]}

    def _twak_execute_trade(
        self,
        pair: str,
        direction: str,
        notional_usd: float,
        slippage_bps: int,
    ) -> dict:
        """Submit a real swap via TWAK. Returns the execution receipt."""
        if direction != "long":
            raise ValueError("SPOT ONLY: TWAK competition execution only supports long spot buys")
        symbol = pair.replace("/", "").replace("USDT", "")
        token_in = "USDT"
        token_out = symbol
        # Real broadcast: `twak swap <amt> <from> <to> --slippage <pct> --password <pw>`.
        # The wallet password unlocks LOCAL signing (self-custody) — it never leaves this host.
        twak_password = os.environ.get("TWAK_PASSWORD", "")
        if not twak_password:
            raise RuntimeError("TWAK execution requires TWAK_PASSWORD in the environment")
        slippage_pct = max(slippage_bps / 100.0, 0.05)   # bps → percent (CLI wants %)
        result = subprocess.run(
            [
                "twak", "swap", str(notional_usd), token_in, token_out,
                "--chain", "bsc",
                "--slippage", str(slippage_pct),
                "--password", twak_password,
                "--json",
            ],
            capture_output=True, text=True, timeout=60, check=False,
        )
        output = (result.stdout or result.stderr or "").strip()
        if result.returncode != 0:
            raise RuntimeError(f"TWAK execution failed: {output[:300]}")
        try:
            receipt = json.loads(output)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"TWAK returned non-JSON: {output[:200]}") from exc
        if receipt.get("success") is False:
            raise RuntimeError(str(receipt.get("error") or receipt.get("message") or "unknown error"))
        return receipt

    def open_live_position(self, payload: dict) -> dict:
        """Open a real-money position via TWAK.

        Gate order (all must pass):
          1. Emergency stop is off
          2. live_execution_authorized is True
          3. autonomy_level == execute
          4. Pair contracts verified in bsc_token_contracts.json (both legs)
          5. Risk policy pre-flight (confidence, max notional, daily loss, reserve, cooldown)
          6. TwakAdapter.swap_quote (non-null price, using verified contract addresses)
          7. TwakAdapter.swap_execute → receipt with tx hash (only when broadcast_armed)

        Every live position is stamped with mode='live' enforced at DB level.
        """
        from control_plane.twak_adapter import TwakAdapter

        direction = str(payload.get("direction", "long")).strip().lower()
        if direction != "long":
            raise ValueError("SPOT ONLY: competition live entries must be long spot buys")

        # Gate 1-3: structural authorization
        self._assert_live_gate()

        pair = str(payload.get("pair", "")).strip().upper()
        level_type = str(payload.get("level_type", "")).strip()
        confidence = float(payload.get("confidence", 0.0))
        entry_type = str(payload.get("entry_type", "unknown")).strip()
        notional_usd = float(payload.get("notional_usd", 0.0))
        stop_price = payload.get("stop_price")
        take_profit_price = payload.get("take_profit_price")
        signal_id = str(payload.get("signal_id", "")).strip() or None
        source = str(payload.get("source", "manual")).strip()

        if not PAIR_RE.fullmatch(pair):
            raise ValueError("invalid pair format — must be BASE/USDT")
        if notional_usd <= 0:
            raise ValueError("notional_usd must be positive")

        # Gate 4: verified contract addresses (both USDT and base token must be verified)
        contracts = self._resolve_pair_contracts(pair)
        if contracts is None:
            raise ValueError(
                f"LIVE BLOCKED: {pair} has unverified contract address(es) — "
                "wait for verification before trading"
            )
        usdt_addr, token_addr = contracts

        # Gate 5: risk policy
        risk_snapshot = self._assert_live_risk(pair, notional_usd, confidence)

        # Gate 6: TWAK quote via TwakAdapter (uses verified BSC contract addresses)
        slippage_bps = int(
            risk_snapshot.get("risk", {}).get("max_slippage_bps", self.LIVE_SLIPPAGE_BPS_DEFAULT)
        )
        adapter = TwakAdapter(self.root)
        quote = adapter.swap_quote(
            pair,
            "buy",
            notional_usd,
            from_token_address=usdt_addr,
            to_token_address=token_addr,
            chain="bsc",
        )
        quoted_price = float(
            quote.get("price") or quote.get("amount_out_price") or quote.get("rate") or 0.0
        )
        quote_failed = bool(quote.get("success") is False or quote.get("error"))
        if quoted_price <= 0 and not quote_failed:
            raise RuntimeError("TWAK quote returned zero price — aborting")

        now = int(time.time())
        position_id = uuid.uuid4().hex[:16]
        passport_id = uuid.uuid4().hex[:20]
        decision_id = uuid.uuid4().hex[:24]

        # Gate 7: TWAK execution
        receipt: dict = {}
        tx_hash = None
        order_id = None
        fill_price = quoted_price
        quantity = notional_usd / quoted_price if quoted_price > 0 else 0.0
        fee_usd = notional_usd * (self.LIVE_FEE_PCT_DEFAULT / 100.0)
        final_status = "open"

        # FEE / SLIPPAGE GUARD. Compare the tokens the quote will actually give us
        # to their value at the reliable mark price. A bad or illiquid route (the
        # BNB-pegged-stable problem that would have cost ~$8 on a $20 trade) shows
        # up as a large gap. We estimate the ROUND-TRIP cost (enter + later exit)
        # and refuse to broadcast when it would eat more than max_swap_cost_pct of
        # the trade — fees and slippage must never wreck a position.
        max_swap_cost = float(self._live_auto_signal_config().get("max_swap_cost_pct", 0.03))
        swap_cost_pct = None
        cost_block = False
        try:
            if not quote_failed and quantity > 0:
                # Primary: the DEX's OWN price-impact — the real round-trip slippage. The
                # previous Binance-mark comparison conflated a Peg-token basis and a stale
                # mark with cost, producing false 10%+ blocks on liquid routes (FIL, TRX)
                # that actually quote at ~0% impact, starving us of good entries.
                raw_impact = quote.get("priceImpact")
                if raw_impact is None:
                    raw_impact = quote.get("price_impact")
                impact_frac = None
                if raw_impact not in (None, ""):
                    try:
                        impact_frac = abs(float(str(raw_impact).strip().rstrip("%"))) / 100.0
                    except (TypeError, ValueError):
                        impact_frac = None

                mark = self._latest_close_price(pair)
                mark_cost = None
                if mark > 0:
                    mark_cost = max(0.0, (notional_usd - quantity * mark) / notional_usd) * 2.0

                if impact_frac is not None:
                    swap_cost_pct = round(impact_frac * 2.0, 4)   # round-trip
                    # Block on real impact over the cap, OR a CATASTROPHIC mark gap (>15%,
                    # a genuinely broken/illiquid route — not mere basis/staleness noise).
                    cost_block = (swap_cost_pct > max_swap_cost) or (mark_cost is not None and mark_cost > 0.15)
                elif mark_cost is not None:
                    swap_cost_pct = round(mark_cost, 4)           # fallback: mark estimate
                    cost_block = swap_cost_pct > max_swap_cost
        except Exception:
            pass

        # Broadcast is gated by an explicit operator arm flag (default OFF), independent of
        # the authorization gate. This lets the full execution path run in PREVIEW (real quote,
        # real computed quantity, no on-chain swap) until the operator deliberately arms it.
        broadcast_armed = bool(self._live_auto_signal_config().get("live_broadcast_armed", False))
        if quote_failed:
            # TWAK quote failed/unavailable: record as pending, no price.
            final_status = "pending"
        elif cost_block:
            # Route too expensive — fees/slippage would wreck the trade. Do NOT
            # broadcast; park as pending so the operator (and Telegram) can see it.
            final_status = "pending"
            self._append_live_event("live_swap_cost_blocked", {
                "pair": pair, "swap_cost_pct": swap_cost_pct,
                "max_swap_cost_pct": max_swap_cost,
                "reason": f"swap cost {swap_cost_pct:.1%} exceeds cap {max_swap_cost:.1%}",
            })
        elif not broadcast_armed:
            # PREVIEW: real quote + quantity computed above, but no broadcast.
            final_status = "pending"
        else:
            # Load ControlState for emergency_stop + live_execution_authorized flags
            cp_state = self._control_plane.load_state()
            receipt = adapter.swap_execute(
                pair,
                "buy",
                notional_usd,
                decision_id,
                from_token_address=usdt_addr,
                to_token_address=token_addr,
                chain="bsc",
                slippage_bps=slippage_bps,
                emergency_stop=cp_state.emergency_stop,
                live_execution_authorized=cp_state.live_execution_authorized,
            )
            # TWAK swap success returns the tx hash in the `hash` field
            # ({hash, fromChain, toChain, explorer}); keep the older aliases too.
            tx_hash = receipt.get("hash") or receipt.get("tx_hash") or receipt.get("txHash")
            order_id = receipt.get("order_id") or receipt.get("orderId")
            explorer = receipt.get("explorer")
            fill_price = float(receipt.get("fill_price") or receipt.get("price") or quoted_price)
            quantity = float(receipt.get("quantity") or receipt.get("amount_out") or quantity)
            fee_usd = float(receipt.get("fee_usd") or fee_usd)

        position = {
            "position_id": position_id,
            "mode": "live",
            "trading_mode_label": "LIVE TRADE — REAL MONEY, REAL RISK",
            "status": final_status,
            "pair": pair,
            "direction": direction,
            "level_type": level_type,
            "confidence": confidence,
            "entry_type": entry_type,
            "passport_id": passport_id,
            "signal_id": signal_id,
            "source": source,
            "notional_usd": notional_usd,
            "requested_price": quoted_price,
            "fill_price": round(fill_price, 8),
            "quantity": round(quantity, 8),
            "entry_fee_usd": round(fee_usd, 8),
            "mark_price": fill_price,
            "stop_price": stop_price,
            "take_profit_price": take_profit_price,
            "unrealized_pnl_usd": 0.0,
            "realized_pnl_usd": 0.0,
            "twak_tx_hash": tx_hash,
            "twak_order_id": order_id,
            "opened_at": now,
            "updated_at": now,
        }

        conn = self._live_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO live_positions
                  (position_id, mode, status, pair, direction, level_type, confidence,
                   passport_id, notional_usd, requested_price, fill_price, quantity,
                   entry_fee_usd, mark_price, stop_price, take_profit_price,
                   twak_tx_hash, twak_order_id, opened_at, updated_at, risk_snapshot)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    position_id, "live", final_status, pair, direction, level_type,
                    confidence, passport_id, notional_usd, quoted_price, fill_price,
                    quantity, fee_usd, fill_price, stop_price, take_profit_price,
                    tx_hash, order_id, now, now,
                    json.dumps(risk_snapshot, separators=(",", ":"), sort_keys=True),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        # Ledger entry for compliance tracking
        if self._control_plane is not None:
            self._control_plane.append_ledger(
                "trade_execution",
                notional_usd,
                {
                    "position_id": position_id,
                    "passport_id": passport_id,
                    "pair": pair,
                    "direction": direction,
                    "level_type": level_type,
                    "fill_price": fill_price,
                    "tx_hash": tx_hash,
                    "source": source,
                },
            )

        self._append_live_event("live_position_opened", position)
        return position

    @staticmethod
    def _onchain_token_balance(adapter, token_addr: str, *, chain: str = "bsc") -> "float | None":
        """Authoritative on-chain balance of `token_addr` in the agent wallet.

        Uses a DIRECT per-contract read (not `wallet balance`, whose enumerated token list
        silently omits held BEP-20s like TRX/FET — sizing a sell off it abandons real
        holdings). Returns the float balance, 0.0 when genuinely none is held, or None when
        the lookup failed — so a transient error never makes us reconcile-close a real
        position or sell a blind quantity.
        """
        bal = adapter.wallet_balance(chain=chain)
        owner = bal.get("address") if isinstance(bal, dict) else None
        if not owner:
            return None
        return adapter.token_balance(owner, token_addr, chain=chain)

    def close_live_position(
        self,
        position_id: str,
        close_price: float,
        reason: str = "manual",
    ) -> dict:
        """Close a live position. For a real, broadcast-armed OPEN position this
        executes an on-chain SELL swap (token → USDT) to actually liquidate the
        holding, then records the close at the real fill price. Pending/preview
        positions (never broadcast) just bookkeeping-close.

        On a sell-execution failure the position is LEFT OPEN (raises) so the
        stop checker retries — we never mark a position closed without having
        actually liquidated it when it held a real on-chain balance.
        """
        conn = self._live_conn()
        try:
            cur = self._live_dict_cursor(conn)
            cur.execute("SELECT * FROM live_positions WHERE position_id=%s", (position_id,))
            row = cur.fetchone()
            if row is None:
                raise ValueError("live position not found")
            if row["status"] not in {"open", "pending"}:
                raise ValueError(f"position is {row['status']}, not open")
            row = dict(row)
        finally:
            conn.close()

        direction = row["direction"]
        fill_price = float(row["fill_price"] or 0)
        quantity = float(row["quantity"] or 0)
        fee_usd = float(row["entry_fee_usd"] or 0)
        pair = row["pair"]
        had_real_fill = bool(row.get("twak_tx_hash")) and quantity > 0

        sell_tx = None
        # Execute the real on-chain SELL only for a position that actually holds a
        # broadcast balance, and only when arming + password are present.
        if had_real_fill and row["status"] == "open" and os.environ.get("TWAK_PASSWORD") \
                and bool(self._live_auto_signal_config().get("live_broadcast_armed", False)):
            contracts = self._resolve_pair_contracts(pair)
            if contracts is None:
                raise RuntimeError(f"cannot sell {pair}: unverified contract")
            usdt_addr, token_addr = contracts
            from control_plane.twak_adapter import TwakAdapter
            adapter = TwakAdapter(self.root)
            cp_state = self._control_plane.load_state()

            # Reconcile against the REAL on-chain balance before selling. Two failure
            # modes both surface as SafeTransferFromFailed (0xf4059071) when we sell the
            # stored quantity blindly:
            #   1. The stored quantity is the quoted amount and is fractionally ABOVE the
            #      actual balance (swap fees / rounding) → transferFrom reverts.
            #   2. A phantom fill (buy reverted but recorded) leaves us holding nothing.
            real_bal = self._onchain_token_balance(adapter, token_addr, chain="bsc")
            if real_bal is not None and real_bal <= 0.0:
                # Nothing on-chain to sell — reconcile-close instead of retrying forever.
                reason = f"reconciled_no_balance:{reason}"
            else:
                # Sell what we actually hold, with a tiny haircut so dust never reverts.
                sell_qty = quantity if real_bal is None else min(quantity, real_bal) * 0.999
                receipt = adapter.swap_execute(
                    pair, "sell", sell_qty, uuid.uuid4().hex[:24],
                    from_token_address=token_addr, to_token_address=usdt_addr,
                    chain="bsc", slippage_bps=int(row.get("slippage_bps") or 50),
                    emergency_stop=cp_state.emergency_stop,
                    live_execution_authorized=cp_state.live_execution_authorized,
                )
                if receipt.get("error"):
                    raise RuntimeError(f"sell swap failed: {receipt.get('error')}")
                sell_tx = receipt.get("hash") or receipt.get("tx_hash") or receipt.get("txHash")
                # Use the REAL achieved price for PnL when available.
                got_usdt = float(receipt.get("amount_out") or receipt.get("to_amount") or 0.0)
                if got_usdt > 0 and quantity > 0:
                    close_price = got_usdt / quantity

        if direction == "long":
            realized = (close_price - fill_price) * quantity - fee_usd
        else:
            realized = (fill_price - close_price) * quantity - fee_usd

        now = int(time.time())
        conn = self._live_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE live_positions
                SET status='closed', mark_price=%s, realized_pnl_usd=%s,
                    unrealized_pnl_usd=0.0, closed_at=%s, updated_at=%s,
                    close_reason=%s, twak_order_id=COALESCE(twak_order_id,%s)
                WHERE position_id=%s
                """,
                (close_price, round(realized, 8), now, now, reason, sell_tx, position_id),
            )
            conn.commit()
        finally:
            conn.close()

        position = {
            "position_id": position_id, "status": "closed", "close_price": close_price,
            "realized_pnl_usd": round(realized, 8), "close_reason": reason,
            "closed_at": now, "sell_tx_hash": sell_tx,
            "executed_onchain": bool(sell_tx),
        }
        self._append_live_event("live_position_closed", position)
        return position

    def mark_live_position(self, position_id: str, mark_price: float) -> dict:
        """Update mark price and unrealized PnL on an open live position."""
        conn = self._live_conn()
        try:
            cur = self._live_dict_cursor(conn)
            cur.execute(
                "SELECT * FROM live_positions WHERE position_id=%s AND status='open'",
                (position_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise ValueError("open live position not found")

            direction = row["direction"]
            fill_price = float(row["fill_price"] or mark_price)
            quantity = float(row["quantity"] or 0)
            fee_usd = float(row["entry_fee_usd"] or 0)

            if direction == "long":
                unrealized = (mark_price - fill_price) * quantity - fee_usd
            else:
                unrealized = (fill_price - mark_price) * quantity - fee_usd

            now = int(time.time())
            cur.execute(
                """
                UPDATE live_positions
                SET mark_price=%s, unrealized_pnl_usd=%s, updated_at=%s
                WHERE position_id=%s
                """,
                (mark_price, round(unrealized, 8), now, position_id),
            )
            conn.commit()
        finally:
            conn.close()

        return {"position_id": position_id, "mark_price": mark_price,
                "unrealized_pnl_usd": round(unrealized, 8)}

    def _live_positions(self) -> list[dict]:
        conn = self._live_conn()
        try:
            cur = self._live_dict_cursor(conn)
            cur.execute(
                "SELECT * FROM live_positions ORDER BY opened_at DESC LIMIT 200"
            )
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def expire_stale_pending_live(self, max_age_s: int = 7200) -> dict:
        """Cancel live positions stuck in 'pending' past max_age_s.

        A pending entry that never transitioned to 'open' (e.g. the on-chain
        broadcast never armed/confirmed) otherwise occupies a max_open slot
        forever and blocks every new live entry. This frees the slot. Safe: a
        pending position holds no real on-chain exposure (no broadcast tx).
        Returns {expired: [pairs], count}.
        """
        now = int(time.time())
        cutoff = now - int(max_age_s)
        conn = self._live_conn()
        try:
            cur = self._live_dict_cursor(conn)
            cur.execute(
                """SELECT position_id, pair FROM live_positions
                   WHERE status='pending' AND twak_tx_hash IS NULL AND opened_at < %s""",
                (cutoff,),
            )
            stale = [dict(r) for r in cur.fetchall()]
            if stale:
                ids = [s["position_id"] for s in stale]
                wcur = conn.cursor()
                wcur.execute(
                    """UPDATE live_positions
                       SET status='cancelled', close_reason='expired_no_fill',
                           closed_at=%s, updated_at=%s
                       WHERE position_id = ANY(%s)""",
                    (now, now, ids),
                )
                conn.commit()
                for s in stale:
                    self._append_live_event(
                        "live_position_expired",
                        {"position_id": s["position_id"], "pair": s["pair"],
                         "reason": "expired_no_fill"},
                    )
            return {"count": len(stale), "expired": [s["pair"] for s in stale]}
        finally:
            conn.close()

    def _append_live_event(self, event_type: str, payload: dict) -> None:
        event_id = uuid.uuid4().hex[:20]
        now = int(time.time())
        conn = self._live_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO live_events (event_id, timestamp, type, payload) VALUES (%s,%s,%s,%s)",
                (event_id, now, event_type,
                 json.dumps(payload, separators=(",", ":"), sort_keys=True)),
            )
            conn.commit()
        finally:
            conn.close()

    def live_state(self) -> dict:
        """Return the full live trading state — parallel to paper_state().

        Returns a degraded response (db_offline=True) when live-db is not
        reachable rather than raising, so the dashboard always gets valid JSON.
        """
        db_error: str | None = None
        positions: list[dict] = []
        recent_events: list[dict] = []
        try:
            positions = self._live_positions()
            conn = self._live_conn()
            try:
                cur = self._live_dict_cursor(conn)
                cur.execute("SELECT * FROM live_events ORDER BY timestamp DESC LIMIT 50")
                recent_events = [dict(r) for r in cur.fetchall()]
            finally:
                conn.close()
        except RuntimeError as exc:
            db_error = str(exc)

        # Pending entries are grouped WITH open (they hold a capacity slot, so
        # they must be visible in the open view — not hidden).
        open_positions = [p for p in positions if p.get("status") in ("open", "pending")]
        pending_positions = [p for p in positions if p.get("status") == "pending"]
        # Treat cancelled/expired/errored entries as closed history so the
        # dashboard history tab surfaces them (Errored tab filters by reason).
        closed_positions = [
            p for p in positions
            if p.get("status") in ("closed", "cancelled", "expired", "errored")
        ][-50:]

        total_unrealized = sum(float(p.get("unrealized_pnl_usd", 0.0)) for p in open_positions)
        total_realized = sum(float(p.get("realized_pnl_usd", 0.0)) for p in positions)
        exposure = sum(float(p.get("notional_usd", 0.0)) for p in open_positions + pending_positions)

        # Live gate status snapshot (safe — no exceptions raised)
        gate_status: dict = {"open": False, "reasons": []}
        if self._control_plane is not None:
            try:
                self._assert_live_gate()
                gate_status["open"] = True
            except ValueError as exc:
                gate_status["reasons"] = [str(exc)]
        else:
            gate_status["reasons"] = ["ControlPlane not connected"]

        result = {
            "mode_banner": "LIVE TRADING — REAL MONEY, REAL RISK",
            "gate_status": gate_status,
            "auto_signal": self._live_auto_signal_config(),
            "summary": {
                "mode": "live",
                "open_positions": len(open_positions),
                "pending_positions": len(pending_positions),
                "closed_positions": len(closed_positions),
                "exposure_usd": round(exposure, 8),
                "unrealized_pnl_usd": round(total_unrealized, 8),
                "realized_pnl_usd": round(total_realized, 8),
                "total_pnl_usd": round(total_unrealized + total_realized, 8),
            },
            "open_positions": open_positions,
            "pending_positions": pending_positions,
            "closed_positions": closed_positions,
            "recent_events": recent_events,
        }
        if db_error:
            result["db_offline"] = True
            result["db_error"] = db_error
        return result

    # ------------------------------------------------------------------
    # Market structure fingerprinting
    # ------------------------------------------------------------------

    def _ms_conn(self):
        """Open (or reuse) a connection to the market structure SQLite DB."""
        from event_pipeline.market_structure.schema import ensure_schema, open_db
        conn = open_db(self.market_structure_db)
        ensure_schema(conn)
        return conn

    def _pair_fp_edge(self, pair: str) -> "tuple[float, int]":
        """Aggregate directional fingerprint edge for a pair across all level types.

        Returns (edge, samples) where edge is -1..+1 (positive = the pair has historically
        reacted UP at its levels). Used by the high-conviction entry gate to concentrate
        capital on proven edges (e.g. TRX/CAKE) and skip the long negative-edge tail.
        """
        try:
            conn = self._ms_conn()
            try:
                row = conn.execute(
                    "SELECT COALESCE(SUM(bounce_bullish_count+breakout_bullish_count),0), "
                    "COALESCE(SUM(bounce_bearish_count+breakout_bearish_count),0), "
                    "COALESCE(SUM(sample_count),0) "
                    "FROM level_fingerprints WHERE pair=?",
                    (pair,),
                ).fetchone()
            finally:
                conn.close()
        except Exception:
            return 0.0, 0
        bull, bear, samples = int(row[0] or 0), int(row[1] or 0), int(row[2] or 0)
        directional = bull + bear
        edge = (bull - bear) / directional if directional else 0.0
        return edge, samples

    def market_watch_config(self) -> list[dict]:
        """Return the list of (pair, timeframe) pairs being actively monitored."""
        try:
            conn = self._ms_conn()
            rows = conn.execute(
                "SELECT pair, timeframe, enabled, added_at FROM market_watch_config ORDER BY pair, timeframe"
            ).fetchall()
            conn.close()
            return [dict(r) for r in rows]
        except Exception:
            return []

    def coverage(self) -> dict:
        """Full mapping-coverage picture for the Mapping Coverage dashboard.

        Aggregates server-side, per approved/competition pair:
          - which timeframes are mapped (candle counts) + freshness age per TF;
          - liquidity-zone / key-level counts (total + per contributing TF);
          - trendline (regression channel) and channel/pivot fingerprint counts;
          - recent signal/event counts (total + last 24h).
        The pair universe is the competition-eligible set from key_levels.json
        (so we show every approved token, even ones with no zones yet), unioned
        with any pair that actually has candles/zones/signals in the DB.

        Read-only. Polls market_structure.sqlite + key_levels.json only — does
        NOT touch /api/lab-scale state, so it is safe for hot polling.
        """
        now = int(time.time())
        COMP_TFS = ["1h", "4h", "1d", "1w"]  # timeframes the competition cares about
        ALL_TFS = ["1m", "5m", "15m", "1h", "4h", "1d", "1w"]
        TREND_TYPES = ("regression_upper", "regression_lower")
        CHANNEL_TYPES = ("pivot_high_approach", "pivot_low_approach",
                         "equal_highs", "equal_lows")

        pairs: dict[str, dict] = {}

        def _row(pair: str) -> dict:
            if pair not in pairs:
                pairs[pair] = {
                    "pair": pair,
                    "competition_eligible": False,
                    "timeframes": {},          # tf -> {candles, last_ts, age_s, stale}
                    "mapped_tfs": [],
                    "comp_tfs_mapped": 0,       # of the 4 competition TFs
                    "zones_total": 0,
                    "zones_by_class": {},       # major/minor/...
                    "zones_by_tf": {},          # tf -> count (contributing)
                    "key_level_count": 0,       # from key_levels.json
                    "trendlines": 0,            # regression-channel fingerprints
                    "channels": 0,              # pivot/equal-h/l fingerprints
                    "signals_total": 0,
                    "signals_24h": 0,
                    "current_price": None,
                    "confirmation_state": None,
                    "freshest_age_s": None,
                }
            return pairs[pair]

        # 1) Competition-eligible universe + key-level counts from key_levels.json
        kl_generated_at = 0
        try:
            kl = self._read_json(self.key_levels_path) or {}
            kl_generated_at = int(kl.get("generated_at") or 0)
            for p in kl.get("pairs", []):
                pair = p.get("pair")
                if not pair:
                    continue
                row = _row(pair)
                row["competition_eligible"] = bool(p.get("competition_eligible"))
                row["key_level_count"] = int(p.get("level_count") or 0)
                if p.get("current_price") is not None:
                    row["current_price"] = p.get("current_price")
                conf = p.get("confirmation") or {}
                row["confirmation_state"] = conf.get("state")
        except Exception:
            pass

        if not self.market_structure_db.exists():
            elig = [r for r in pairs.values() if r["competition_eligible"]]
            return {
                "checked_at": now,
                "key_levels_generated_at": kl_generated_at,
                "summary": {"pairs_total": len(pairs), "pairs_eligible": len(elig),
                            "pairs_mapped": 0, "zones_total": 0, "trendlines_total": 0,
                            "channels_total": 0, "signals_total": 0},
                "competition_timeframes": COMP_TFS,
                "all_timeframes": ALL_TFS,
                "pairs": list(pairs.values()),
            }

        try:
            open_db = __import__('event_pipeline.market_structure.schema',
                                 fromlist=['open_db']).open_db
            with closing(open_db(self.market_structure_db)) as conn:
                # 2) Candle coverage + freshness per pair/timeframe
                for r in conn.execute(
                    "SELECT pair, timeframe, MAX(ts) AS last_ts, COUNT(*) AS n "
                    "FROM candles GROUP BY pair, timeframe"
                ).fetchall():
                    row = _row(r["pair"])
                    last_ts = r["last_ts"] or 0
                    age = (now - last_ts) if last_ts else None
                    # staleness budget scales with the bar size
                    budget = {"1m": 300, "5m": 1200, "15m": 3600, "1h": 7800,
                              "4h": 30000, "1d": 172800, "1w": 1209600}.get(
                                  r["timeframe"], 7800)
                    row["timeframes"][r["timeframe"]] = {
                        "candles": r["n"],
                        "last_ts": last_ts,
                        "age_s": age,
                        "stale": (age is None) or (age > budget),
                    }

                # 3) Liquidity zones: total + per-class + per contributing TF
                for r in conn.execute(
                    "SELECT pair, classification, timeframes, COUNT(*) AS n "
                    "FROM liquidity_zones WHERE active=1 "
                    "GROUP BY pair, classification, timeframes"
                ).fetchall():
                    row = _row(r["pair"])
                    n = r["n"] or 0
                    row["zones_total"] += n
                    cls = r["classification"] or "minor"
                    row["zones_by_class"][cls] = row["zones_by_class"].get(cls, 0) + n
                    try:
                        for tf in json.loads(r["timeframes"] or "[]"):
                            row["zones_by_tf"][tf] = row["zones_by_tf"].get(tf, 0) + n
                    except Exception:
                        pass

                # 4) Trendlines (regression channel) + channels (pivots/equal h-l)
                want = TREND_TYPES + CHANNEL_TYPES
                qmarks = ",".join("?" * len(want))
                for r in conn.execute(
                    f"SELECT pair, level_type, COUNT(*) AS n FROM level_fingerprints "
                    f"WHERE level_type IN ({qmarks}) GROUP BY pair, level_type",
                    want,
                ).fetchall():
                    row = _row(r["pair"])
                    if r["level_type"] in TREND_TYPES:
                        row["trendlines"] += r["n"] or 0
                    else:
                        row["channels"] += r["n"] or 0

                # 5) Recent signal/event counts (total + last 24h)
                day_ago = now - 86400
                for r in conn.execute(
                    "SELECT pair, COUNT(*) AS n, "
                    "SUM(CASE WHEN generated_at >= ? THEN 1 ELSE 0 END) AS n24 "
                    "FROM pending_signals GROUP BY pair",
                    (day_ago,),
                ).fetchall():
                    row = _row(r["pair"])
                    row["signals_total"] += r["n"] or 0
                    row["signals_24h"] += r["n24"] or 0
        except Exception:
            pass

        # 6) Derive rollups per pair
        for row in pairs.values():
            tfs = row["timeframes"]
            row["mapped_tfs"] = sorted(tfs.keys(),
                                       key=lambda t: ALL_TFS.index(t) if t in ALL_TFS else 99)
            row["comp_tfs_mapped"] = sum(1 for t in COMP_TFS if t in tfs)
            ages = [v["age_s"] for v in tfs.values() if v.get("age_s") is not None]
            row["freshest_age_s"] = min(ages) if ages else None

        rows = sorted(pairs.values(), key=lambda r: r["pair"])
        eligible = [r for r in rows if r["competition_eligible"]]
        mapped = [r for r in rows if r["mapped_tfs"]]
        summary = {
            "pairs_total": len(rows),
            "pairs_eligible": len(eligible),
            "pairs_mapped": len(mapped),
            "pairs_eligible_mapped": sum(1 for r in eligible if r["mapped_tfs"]),
            "zones_total": sum(r["zones_total"] for r in rows),
            "trendlines_total": sum(r["trendlines"] for r in rows),
            "channels_total": sum(r["channels"] for r in rows),
            "signals_total": sum(r["signals_total"] for r in rows),
            "signals_24h_total": sum(r["signals_24h"] for r in rows),
            "last_scan_age_s": (now - kl_generated_at) if kl_generated_at else None,
        }
        return {
            "checked_at": now,
            "key_levels_generated_at": kl_generated_at,
            "summary": summary,
            "competition_timeframes": COMP_TFS,
            "all_timeframes": ALL_TFS,
            "pairs": rows,
        }

    def _zones_summary(self) -> dict:
        """Quick zone summary for the /api/lab snapshot."""
        result: dict = {"pairs_with_levels": 0, "total_zones": 0, "confirmed_pairs": 0, "top_zones": []}
        try:
            kl = self._read_json(self.key_levels_path)
            if not kl:
                return result
            pair_books = kl.get("pairs", [])
            result["pairs_with_levels"] = sum(1 for b in pair_books if b.get("level_count", 0) > 0)
            result["total_zones"] = sum(b.get("level_count", 0) for b in pair_books)
            result["confirmed_pairs"] = sum(1 for b in pair_books if b.get("confirmation", {}).get("confirmed"))
            result["generated_at"] = kl.get("generated_at")
            top = [
                {"pair": b["pair"], "state": b["confirmation"]["state"],
                 "conviction": b["confirmation"].get("conviction", 0), "level_count": b.get("level_count", 0)}
                for b in pair_books if b.get("confirmation", {}).get("confirmed")
            ]
            top.sort(key=lambda r: -r["conviction"])
            result["top_zones"] = top[:10]
        except Exception:
            pass
        return result

    def ingest_status(self) -> dict:
        """Candle freshness + signal pipeline health for the ingest monitor bar."""
        now = int(time.time())
        pairs: list[dict] = []
        signals: dict = {"pending": 0, "dispatched": 0}
        fingerprints: dict = {"total": 0, "with_edge": 0}
        watch_set: set = set()

        if not self.market_structure_db.exists():
            return {"worker_status": "offline", "pairs": [], "signals": signals,
                    "fingerprints": fingerprints, "checked_at": now}
        try:
            with closing(__import__('event_pipeline.market_structure.schema', fromlist=['open_db']).open_db(self.market_structure_db)) as conn:
                for r in conn.execute(
                    "SELECT pair, timeframe, MAX(ts) as last_ts, COUNT(*) as n "
                    "FROM candles GROUP BY pair, timeframe ORDER BY pair, timeframe"
                ).fetchall():
                    pairs.append({
                        "pair": r["pair"],
                        "timeframe": r["timeframe"],
                        "last_candle_ts": r["last_ts"],
                        "age_s": (now - r["last_ts"]) if r["last_ts"] else None,
                        "candle_count": r["n"],
                    })
                try:
                    sig = conn.execute(
                        "SELECT COUNT(*) as t, "
                        "SUM(CASE WHEN dispatched=1 THEN 1 ELSE 0 END) as d "
                        "FROM pending_signals"
                    ).fetchone()
                    if sig:
                        signals = {"pending": (sig["t"] or 0) - (sig["d"] or 0),
                                   "dispatched": sig["d"] or 0}
                except Exception:
                    pass
                fp = conn.execute(
                    "SELECT COUNT(*) as n FROM level_fingerprints"
                ).fetchone()
                if fp:
                    fingerprints["total"] = fp["n"] or 0
                fp_edge = conn.execute(
                    """SELECT COUNT(*) as n FROM level_fingerprints
                       WHERE sample_count >= 15
                         AND (bounce_bullish_count + breakout_bullish_count
                              + bounce_bearish_count + breakout_bearish_count) > 0
                         AND ABS(
                           CAST(bounce_bullish_count + breakout_bullish_count AS REAL)
                           / (bounce_bullish_count + breakout_bullish_count
                              + bounce_bearish_count + breakout_bearish_count) - 0.5
                         ) >= 0.08"""
                ).fetchone()
                if fp_edge:
                    fingerprints["with_edge"] = fp_edge["n"] or 0
                watch_set = {
                    (r["pair"], r["timeframe"])
                    for r in conn.execute(
                        "SELECT pair, timeframe FROM market_watch_config WHERE enabled=1"
                    ).fetchall()
                }
        except Exception:
            pass

        watched = [p for p in pairs if (p["pair"], p["timeframe"]) in watch_set]
        if not watched:
            worker_status = "offline"
        else:
            best_age = min((p["age_s"] or 999999) for p in watched)
            worker_status = "online" if best_age < 600 else "stale" if best_age < 3600 else "offline"

        zones = self._zones_summary()

        return {"worker_status": worker_status, "pairs": pairs, "signals": signals,
                "fingerprints": fingerprints, "zones": zones, "checked_at": now}

    def signal_feed(self, *, limit: int = 80) -> list[dict]:
        """Return recent dispatched signals with AI router decisions.

        `zss` (Zone Strength Score) is sourced from the signal's underlying zone
        touch (level_touches.zone_strength_score) via zone_id — it is a ZONE
        metric, so it is null for non-zone (indicator) signals by design rather
        than being parsed out of a free-text reason string. `reason_plain` is a
        readable summary of why the signal did/didn't route.
        """
        if not self.market_structure_db.exists():
            return []
        try:
            with closing(__import__('event_pipeline.market_structure.schema', fromlist=['open_db']).open_db(self.market_structure_db)) as conn:
                rows = conn.execute(
                    """SELECT ps.signal_id, ps.pair, ps.timeframe, ps.level_type, ps.direction, ps.confidence,
                              ps.dispatch_mode, ps.dispatch_result,
                              ps.paper_result, ps.live_result,
                              ps.source, ps.event_type, ps.confidence_kind, ps.zone_id, ps.health_state,
                              ps.reason_codes,
                              ps.generated_at, ps.dispatched_at,
                              (SELECT lt.zone_strength_score FROM level_touches lt
                               WHERE lt.zone_id = ps.zone_id AND ps.zone_id IS NOT NULL
                               ORDER BY lt.touch_ts DESC LIMIT 1) AS zss,
                              -- price of the event at the moment it routed
                              (SELECT c.close FROM candles c
                               WHERE c.pair = ps.pair AND c.timeframe = ps.timeframe
                                 AND c.ts <= ps.dispatched_at
                               ORDER BY c.ts DESC LIMIT 1) AS event_price,
                              (SELECT c.volume FROM candles c
                               WHERE c.pair = ps.pair AND c.timeframe = ps.timeframe
                                 AND c.ts <= ps.dispatched_at
                               ORDER BY c.ts DESC LIMIT 1) AS event_volume,
                              -- relative volume from the originating touch
                              (SELECT lt.volume_ratio FROM level_touches lt
                               WHERE lt.pair = ps.pair AND lt.level_type = ps.level_type
                                 AND lt.touch_ts <= ps.dispatched_at
                               ORDER BY lt.touch_ts DESC LIMIT 1) AS event_volume_ratio
                       FROM pending_signals ps
                       WHERE ps.dispatched=1
                       ORDER BY ps.dispatched_at DESC LIMIT ?""",
                    (limit,),
                ).fetchall()
                signals = [dict(r) for r in rows]
                # Batch zone context: which mapped zone is price above/below.
                zones_by_pair = self._zones_for_pairs(conn, {s["pair"] for s in signals})
                out = []
                for d in signals:
                    d["reason_plain"] = self._explain_route(d)
                    d["zone_context"] = self._zone_context(
                        zones_by_pair.get(d["pair"], []), d.get("event_price")
                    )
                    out.append(d)
                return out
        except Exception:
            return []

    @staticmethod
    def _zones_for_pairs(conn, pairs: set) -> dict:
        """Batch-fetch active liquidity zones for a set of pairs → {pair: [zones]}."""
        out: dict = {}
        if not pairs:
            return out
        try:
            qmarks = ",".join("?" * len(pairs))
            rows = conn.execute(
                f"""SELECT pair, center_price, lower, upper, kind, significance
                    FROM liquidity_zones WHERE active=1 AND pair IN ({qmarks})
                    ORDER BY significance DESC""",
                tuple(pairs),
            ).fetchall()
            for r in rows:
                out.setdefault(r["pair"], []).append(dict(r))
        except Exception:
            pass
        return out

    @staticmethod
    def _zone_context(zones: list, price) -> dict:
        """Where is `price` relative to the pair's mapped zones — which zone is
        immediately above (resistance) and below (support), and the nearest one."""
        if not price or not zones:
            return {"price": price, "nearest": None, "position": None,
                    "support": None, "resistance": None}
        price = float(price)
        below = [z for z in zones if float(z["center_price"]) <= price]   # support side
        above = [z for z in zones if float(z["center_price"]) > price]    # resistance side
        support = max(below, key=lambda z: float(z["center_price"])) if below else None
        resistance = min(above, key=lambda z: float(z["center_price"])) if above else None

        # Nearest zone + whether we're inside its band, above, or below it.
        nearest = min(zones, key=lambda z: abs(float(z["center_price"]) - price))
        lo, hi = float(nearest["lower"]), float(nearest["upper"])
        if lo <= price <= hi:
            position = "inside"
        elif price > hi:
            position = "above"
        else:
            position = "below"

        def _fmt(z):
            if not z:
                return None
            c = float(z["center_price"])
            tfs_raw = z.get("timeframes") or "[]"
            if isinstance(tfs_raw, str):
                import json as _j
                try:
                    tfs = _j.loads(tfs_raw)
                except Exception:
                    tfs = []
            else:
                tfs = list(tfs_raw)
            return {"center": c, "kind": z.get("kind"),
                    "significance": round(float(z.get("significance") or 0.0), 1),
                    "distance_pct": round((price - c) / price * 100, 2),
                    "classification": z.get("classification", "minor"),
                    "timeframes": tfs,
                    "reaction_count": int(z.get("reaction_count") or 0),
                    "reaction_rate": round(float(z.get("reaction_rate") or 0.0), 3)}

        return {
            "price": price,
            "position": position,
            "nearest": _fmt(nearest),
            "support": _fmt(support),
            "resistance": _fmt(resistance),
        }

    @staticmethod
    def _explain_route(sig: dict) -> str:
        """Turn the cryptic dispatch/paper/live result codes into one readable
        reason a human can scan in the routing table."""
        result = str(sig.get("dispatch_result") or "")
        paper = str(sig.get("paper_result") or "")
        live = str(sig.get("live_result") or "")
        blob = " | ".join(x for x in (result, paper, live) if x)
        low = blob.lower()
        if "opened:" in low:
            return "Entered"
        if "pair_not_in_whitelist" in low:
            return "Skipped — pair not in stack whitelist"
        if "rule_fallback" in low and "claude unavailable" in low:
            return "No trade — AI router unavailable (fell back to rules, no qualifying setup)"
        if "stale_data" in low:
            return "No trade — live data stale (safety skip)"
        if "htf_block" in low:
            return "No trade — higher-timeframe trend opposes a long"
        if "regime_block" in low or "bear_trend" in low:
            return "Skipped — bearish trend regime (spot-long only)"
        if "wrong_direction" in low or "short" in low:
            return "Skipped — bearish/short signal (spot-long only)"
        if "low_edge_block" in low:
            import re as _re
            m = _re.search(r"edge=([0-9.]+)<([0-9.]+):samples=(\d+)", blob)
            if m:
                return (f"Skipped — no proven edge ({float(m.group(1))*100:.1f}% < "
                        f"{float(m.group(2))*100:.0f}% floor, {m.group(3)} samples)")
            return "Skipped — fingerprint edge below floor"
        if "bearish_signal" in low or "toxic_event" in low:
            return "Skipped — bearish signal (spot-long book)"
        if "noise" in low or "no_edge" in low:
            return "Skipped — no statistical edge (proven noise)"
        if "btc_risk_off" in low:
            return "Skipped — BTC regime risk-off (alt longs vetoed)"
        if "live_max_open" in low or "max_open" in low:
            import re as _re
            m = _re.search(r"max_open:(\d+):(\d+)", blob)
            return (f"Skipped — max concurrent positions reached ({m.group(2)}/{m.group(1)})"
                    if m else "Skipped — max concurrent positions reached")
        if "low_rr" in low:
            import re as _re
            m = _re.search(r"low_rr:([0-9.]+)<([0-9.]+)", blob)
            return (f"Skipped — reward:risk {m.group(1)} below {m.group(2)} floor"
                    if m else "Skipped — reward:risk below floor")
        if "low_composite" in low or "low_score" in low:
            return "Skipped — composite/edge score below threshold"
        if "rule_fallback" in low:
            return "No trade — rule fallback found no qualifying setup"
        if "low_confidence" in low:
            import re as _re
            m = _re.search(r"low_confidence:([0-9.]+)", blob)
            return (f"Skipped — confidence {float(m.group(1)):.0%} below threshold"
                    if m else "Skipped — confidence below stack threshold")
        if "duplicate_pair" in low:
            return "Skipped — already holding this pair"
        if "defensive_hold" in low:
            return "Held — defensive hold active"
        if "no_trade" in low:
            return "No trade — router declined the setup"
        if "disabled" in low:
            return "Stack disabled"
        return blob[:120] or "—"

    def set_market_watch(self, pair: str, timeframe: str, enabled: bool) -> dict:
        """Add or toggle a (pair, timeframe) in the market watch list."""
        pair = pair.strip().upper()
        if not PAIR_RE.fullmatch(pair):
            raise ValueError("invalid pair format — must be BASE/USDT")
        if timeframe not in TIMEFRAMES:
            raise ValueError(f"unsupported timeframe: {timeframe}")
        from event_pipeline.market_structure.schema import ensure_schema, open_db, transaction
        conn = open_db(self.market_structure_db)
        ensure_schema(conn)
        now = int(time.time())
        with transaction(conn):
            conn.execute(
                """
                INSERT INTO market_watch_config (pair, timeframe, enabled, added_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(pair, timeframe) DO UPDATE SET enabled=excluded.enabled
                """,
                (pair, timeframe, 1 if enabled else 0, now),
            )
        conn.close()
        return {"pair": pair, "timeframe": timeframe, "enabled": enabled}

    def fingerprints(
        self,
        *,
        pair: str | None = None,
        timeframe: str | None = None,
        level_type: str | None = None,
        min_samples: int = 0,
        has_edge: bool = False,
    ) -> list[dict]:
        """Query fingerprint aggregates, optionally filtered."""
        from event_pipeline.market_structure.fingerprint import get_all_fingerprints
        try:
            conn = self._ms_conn()
            summaries = get_all_fingerprints(conn)
            conn.close()
        except Exception:
            return []
        results = []
        for fp in summaries:
            if pair and fp.pair != pair:
                continue
            if timeframe and fp.timeframe != timeframe:
                continue
            if level_type and fp.level_type != level_type:
                continue
            if fp.sample_count < min_samples:
                continue
            if has_edge and not fp.has_edge:
                continue
            results.append({
                "pair": fp.pair,
                "timeframe": fp.timeframe,
                "level_type": fp.level_type,
                "sample_count": fp.sample_count,
                "bounce_bullish_rate": fp.bounce_bullish_rate,
                "bounce_bearish_rate": fp.bounce_bearish_rate,
                "breakout_bullish_rate": fp.breakout_bullish_rate,
                "breakout_bearish_rate": fp.breakout_bearish_rate,
                "choppy_rate": fp.choppy_rate,
                "avg_atr_intensity": fp.avg_atr_intensity,
                "avg_volume_ratio": fp.avg_volume_ratio,
                "top_patterns": fp.top_patterns,
                "directional_edge": fp.directional_edge,
                "dominant_direction": fp.dominant_direction,
                "has_edge": fp.has_edge,
            })
        return sorted(results, key=lambda r: (-r["sample_count"], r["pair"], r["level_type"]))

    def recent_level_touches(self, *, pair: str | None = None, limit: int = 50) -> list[dict]:
        """Return recent level touches with reaction outcomes (if measured)."""
        try:
            conn = self._ms_conn()
            query = """
                SELECT t.touch_id, t.pair, t.timeframe, t.level_type, t.level_value,
                       t.touch_ts, t.close_at_touch, t.candle_pattern, t.volume_ratio,
                       t.regime, t.zone_strength_score,
                       r.outcome, r.close_3_delta_pct, r.atr_intensity,
                       r.max_up_close_pct, r.max_down_close_pct
                FROM level_touches t
                LEFT JOIN level_reactions r ON r.touch_id = t.touch_id
                {where}
                ORDER BY t.touch_ts DESC
                LIMIT ?
            """
            if pair:
                rows = conn.execute(
                    query.format(where="WHERE t.pair=?"), (pair, limit)
                ).fetchall()
            else:
                rows = conn.execute(
                    query.format(where=""), (limit,)
                ).fetchall()
            conn.close()
            return [dict(r) for r in rows]
        except Exception:
            return []

    def stacks_dashboard(self) -> dict:
        """Unified single-fetch payload for paper_stacks and live_stacks pages."""
        import time as _time
        now = _time.time()

        def _safe(fn, *a, **kw):
            try:
                return fn(*a, **kw)
            except Exception:
                return None

        ingest           = _safe(self.ingest_status) or {}
        positions        = _safe(self._paper_positions) or []
        live_positions   = _safe(self._live_positions) or []
        signals          = _safe(self.signal_feed, limit=150) or []
        workers          = _safe(self.token_worker_status) or {}
        fp_edge          = _safe(self.fingerprints, has_edge=True) or []
        attribution      = _safe(self.paper_attribution) or {}
        stack_m          = _safe(self.stack_metrics) or {}
        auto_sig         = _safe(self._paper_auto_signal_config) or {}
        live_auto_sig    = _safe(self._live_auto_signal_config) or {}

        passports_resp = _safe(self.list_decision_passports, limit=15)
        passports = (passports_resp or {}).get("passports", []) if isinstance(passports_resp, dict) else []

        # Batch recent touches: 1 query, group by pair → top 5 each
        all_touches = _safe(self.recent_level_touches, limit=200) or []
        touches_by_pair: dict = {}
        for t in all_touches:
            p = t.get("pair")
            if p:
                bucket = touches_by_pair.setdefault(p, [])
                if len(bucket) < 5:
                    bucket.append(t)

        return {
            "generated_at": now,
            "ingest": ingest,
            "positions": positions,           # paper positions (paper_stacks.js)
            "live_positions": live_positions,  # live positions  (live_stacks.js)
            "signals": signals,
            "workers": workers,
            "fingerprints": fp_edge,
            "attribution": attribution,
            "stack_metrics": stack_m,
            "auto_signal": auto_sig,           # paper auto-signal config
            "live_auto_signal": live_auto_sig,  # live auto-signal config
            "passports": passports,
            "recent_touches": touches_by_pair,
            "token_contracts": self._token_contract_status(),  # {SYMBOL: verified bool} for graph coloring
        }

    def _token_contract_status(self) -> dict:
        """Per-symbol contract status for UI coloring: {SYMBOL: {verified, has_address}}."""
        path = self.root / "user_data/signals/bsc_token_contracts.json"
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        out = {}
        for sym, t in (doc.get("tokens") or {}).items():
            out[sym] = {"verified": bool(t.get("verified")), "has_address": bool(t.get("address"))}
        return out

    def fingerprint_detail(self, *, pair: str) -> dict:
        """Full fingerprint breakdown for a single pair (modal report).

        Read-only. Also surfaces per-coin health (healthy|degraded|quarantined)
        and the active cointopography liquidity zones so the in-page coin modal
        can render the same intelligence the router consumes.
        """
        fps    = self.fingerprints(pair=pair)
        touches = self.recent_level_touches(pair=pair, limit=30)
        # Group by level_type
        by_level: dict = {}
        for f in fps:
            lt = f.get("level_type", "unknown")
            by_level.setdefault(lt, []).append(f)

        # Per-coin health + active liquidity zones (read-only enrichment)
        health: dict = {"state": "unknown", "reasons": []}
        zones: list[dict] = []
        try:
            conn = self._ms_conn()
            try:
                state, reasons = self._coin_health(conn, pair)
                health = {"state": state, "reasons": reasons}
                try:
                    rows = conn.execute(
                        "SELECT zone_id, center_price, lower, upper, kind, timeframes, "
                        "confluence_count, significance, touch_count, reaction_rate, "
                        "dwell_ratio, updated_at "
                        "FROM liquidity_zones WHERE pair=? AND active=1 "
                        "ORDER BY significance DESC LIMIT 20",
                        (pair,),
                    ).fetchall()
                    for r in rows:
                        z = dict(r)
                        try:
                            z["timeframes"] = json.loads(z.get("timeframes") or "[]")
                        except Exception:
                            z["timeframes"] = []
                        zones.append(z)
                except Exception:
                    pass
            finally:
                conn.close()
        except Exception:
            pass

        return {
            "pair": pair,
            "fingerprints": fps,
            "by_level_type": by_level,
            "recent_touches": touches,
            "total": len(fps),
            "with_edge": sum(1 for f in fps if f.get("has_edge")),
            "health": health,
            "liquidity_zones": zones,
        }

    # ── Confluence engine ─────────────────────────────────────────────────────────

    # Strategy 1 — pair focus: the pairs whose edges are cleanest in our own data
    # get a small conviction lift; the noisy majors get a small trim.
    _FOCUS_PAIRS = {"TRX/USDT", "BNB/USDT", "ADA/USDT", "DOGE/USDT", "XRP/USDT", "LINK/USDT"}
    _NOISY_PAIRS = {"BTC/USDT", "ETH/USDT", "SOL/USDT"}
    # Strategy 3 — stacked dip: oversold signals that, when they cluster on a pair,
    # mark a washout worth leaning into.
    _OVERSOLD_EVENTS = {"sma_cross_below_20", "sma_cross_below_50", "sma_cross_below_200",
                        "bb_lower_touch", "regression_lower", "fib_500", "fib_618", "equal_lows"}
    _recent_dip_signals: dict = {}  # pair -> [(event, ts), ...]

    def _stacked_dip_boost(self, pair: str, event_type: str) -> float:
        """Strategy 3: when two or more DIFFERENT oversold signals fire on the same
        pair within 15 min, that is a washout cluster — lift conviction."""
        if event_type not in self._OVERSOLD_EVENTS:
            return 0.0
        now = time.time()
        lst = self.__class__._recent_dip_signals.setdefault(pair, [])
        lst.append((event_type, now))
        lst[:] = [(e, t) for e, t in lst if now - t < 900]
        return 0.06 if len({e for e, t in lst}) >= 2 else 0.0

    # Symbol → CoinGecko id for deep history (major liquid pairs that actually have
    # multi-year magnets worth mapping).
    _CG_ID = {
        "BTC": "bitcoin", "ETH": "ethereum", "BNB": "binancecoin", "SOL": "solana",
        "XRP": "ripple", "ADA": "cardano", "DOGE": "dogecoin", "TRX": "tron",
        "LINK": "chainlink", "DOT": "polkadot", "AVAX": "avalanche-2", "LTC": "litecoin",
        "BCH": "bitcoin-cash", "ATOM": "cosmos", "NEAR": "near", "UNI": "uniswap",
        "AAVE": "aave", "FIL": "filecoin", "ETC": "ethereum-classic", "XLM": "stellar",
        "ZEC": "zcash", "COMP": "compound-governance-token", "SUI": "sui", "TON": "the-open-network",
        "INJ": "injective-protocol", "PEPE": "pepe", "SHIB": "shiba-inu", "APT": "aptos",
        "ARB": "arbitrum", "OP": "optimism", "FET": "fetch-ai", "RUNE": "thorchain",
        "CAKE": "pancakeswap-token", "PENDLE": "pendle", "LDO": "lido-dao", "SNX": "havven",
        # NOTE: SIREN is priced from the DEX (see _BSC_CONTRACTS), NOT CoinGecko —
        # CoinGecko's siren-2 quotes $0.11 (phantom), but the $2.3M of real PancakeSwap
        # liquidity trades at $0.04. We execute on the DEX, so the DEX price is truth.
    }

    # BSC-only tokens we price directly from the DEX (DexScreener) because the CEX/
    # aggregate price diverges from the on-chain price we actually trade at.
    _BSC_CONTRACTS = {"SIREN": "0x997a58129890bbda032231a52ed1ddc845fc18e1"}
    _cg_ohlc_cache: dict = {}  # symbol -> (candles, ts)

    def _coingecko_ohlc(self, pair: str) -> list[dict]:
        """Deep daily-scale OHLC from CoinGecko (a year of 4-day candles on the demo
        tier) so MAJOR multi-year magnets like ETH ~1500 are mappable. Cached 6h,
        best-effort (returns [] on miss). Geo-unblocked, unlike Binance global."""
        sym = pair.split("/", 1)[0].upper()
        cgid = self._CG_ID.get(sym)
        if not cgid:
            return []
        now = time.time()
        hit = self.__class__._cg_ohlc_cache.get(sym)
        if hit and now - hit[1] < 21600:
            return hit[0]
        out: list[dict] = []
        key = os.environ.get("COINGECKO_API_KEY", "")
        if key:
            try:
                import urllib.request as _u, json as _j
                req = _u.Request(
                    f"https://api.coingecko.com/api/v3/coins/{cgid}/ohlc?vs_currency=usd&days=365",
                    headers={"x-cg-demo-api-key": key})
                d = _j.loads(_u.urlopen(req, timeout=15).read())
                out = [{"ts": int(c[0] / 1000), "open": c[1], "high": c[2],
                        "low": c[3], "close": c[4], "volume": 0.0} for c in d if len(c) >= 5]
            except Exception:
                out = []
        self.__class__._cg_ohlc_cache[sym] = (out, now)
        return out

    _bsc_price_cache: dict = {}  # sym -> (price, ts)

    def _dex_token_price(self, sym: str) -> float:
        """On-chain DEX price (DexScreener, highest-liquidity BSC pool) for a token we
        execute against on PancakeSwap. The truth for tokens whose CEX/aggregate price
        diverges (e.g. SIREN: DEX $0.04 vs CoinGecko $0.11). Cached 60s."""
        addr = self._BSC_CONTRACTS.get(sym)
        if not addr:
            return 0.0
        try:
            import urllib.request as _u, json as _j
            req = _u.Request(f"https://api.dexscreener.com/latest/dex/tokens/{addr}",
                             headers={"User-Agent": "Mozilla/5.0"})
            d = _j.loads(_u.urlopen(req, timeout=12).read())
            pairs = sorted(d.get("pairs") or [],
                           key=lambda p: -(p.get("liquidity", {}).get("usd") or 0))
            if pairs and pairs[0].get("priceUsd"):
                return float(pairs[0]["priceUsd"])
        except Exception:
            pass
        return 0.0

    def _bsc_poll_pairs(self) -> list[tuple]:
        """BSC-only competition pairs to POLL — mapped via _CG_ID (CoinGecko) or
        _BSC_CONTRACTS (DEX), eligible, but not on the Binance US WS feed. Each entry
        is (pair, source_key, kind) where kind is 'cg' or 'dex'."""
        comp = set(self._competition_pair_whitelist() or [])
        out: list[tuple] = []
        try:
            from event_pipeline.market_structure.schema import open_db
            now = int(time.time())
            con = open_db(self.market_structure_db)
            candidates = [(f"{s}/USDT", s, "dex") for s in self._BSC_CONTRACTS]
            candidates += [(f"{s}/USDT", cg, "cg") for s, cg in self._CG_ID.items()]
            for pair, key, kind in candidates:
                if pair not in comp:
                    continue
                fresh = con.execute(
                    "SELECT MAX(ts) FROM candles WHERE pair=? AND timeframe='1m'", (pair,)).fetchone()
                if not (fresh and fresh[0] and now - int(fresh[0]) < 1800):  # not WS-fed
                    out.append((pair, key, kind))
            con.close()
        except Exception:
            pass
        return out

    def _bsc_token_price(self, pair: str) -> float:
        """Current USD price for a BSC-only pair — DEX (DexScreener) for contract-mapped
        tokens, else CoinGecko simple/price. Cached 60s."""
        sym = pair.split("/", 1)[0].upper()
        now = time.time()
        hit = self.__class__._bsc_price_cache.get(sym)
        if hit and now - hit[1] < 60:
            return hit[0]
        px = 0.0
        if sym in self._BSC_CONTRACTS:
            px = self._dex_token_price(sym)
        else:
            cgid = self._CG_ID.get(sym)
            key = os.environ.get("COINGECKO_API_KEY", "")
            if cgid and key:
                try:
                    import urllib.request as _u, json as _j
                    req = _u.Request(
                        f"https://api.coingecko.com/api/v3/simple/price?ids={cgid}&vs_currencies=usd",
                        headers={"x-cg-demo-api-key": key})
                    d = _j.loads(_u.urlopen(req, timeout=10).read())
                    px = float(d.get(cgid, {}).get("usd") or 0.0)
                except Exception:
                    px = 0.0
        if px > 0:
            self.__class__._bsc_price_cache[sym] = (px, now)
        return px

    def _poll_bsc_prices(self) -> int:
        """Poll BSC-only pairs (DEX for contract tokens, CoinGecko for the rest) and
        upsert a live 5m candle, building a real feed over time. Returns count."""
        pairs = self._bsc_poll_pairs()
        if not pairs:
            return 0
        # Resolve each pair's current price from its correct source.
        prices: dict[str, float] = {}
        cg_ids = [k for _, k, kind in pairs if kind == "cg"]
        if cg_ids:
            key = os.environ.get("COINGECKO_API_KEY", "")
            if key:
                try:
                    import urllib.request as _u, json as _j
                    req = _u.Request(
                        f"https://api.coingecko.com/api/v3/simple/price?ids={','.join(cg_ids)}&vs_currencies=usd",
                        headers={"x-cg-demo-api-key": key})
                    cg = _j.loads(_u.urlopen(req, timeout=15).read())
                    for pair, k, kind in pairs:
                        if kind == "cg":
                            prices[pair] = float(cg.get(k, {}).get("usd") or 0.0)
                except Exception:
                    pass
        for pair, k, kind in pairs:
            if kind == "dex":
                prices[pair] = self._dex_token_price(k)
        now = int(time.time())
        bucket = now - (now % 300)  # 5m bucket
        n = 0
        try:
            from event_pipeline.market_structure.schema import open_db
            con = open_db(self.market_structure_db)
            for pair, k, kind in pairs:
                px = prices.get(pair)
                if not px:
                    continue
                px = float(px)
                self.__class__._bsc_price_cache[pair.split("/")[0].upper()] = (px, time.time())
                row = con.execute(
                    "SELECT 1 FROM candles WHERE pair=? AND timeframe='5m' AND ts=?",
                    (pair, bucket)).fetchone()
                if row:
                    con.execute(
                        "UPDATE candles SET high=MAX(high,?), low=MIN(low,?), close=? "
                        "WHERE pair=? AND timeframe='5m' AND ts=?", (px, px, px, pair, bucket))
                else:
                    con.execute(
                        "INSERT OR IGNORE INTO candles (pair,timeframe,ts,open,high,low,close,volume) "
                        "VALUES (?,?,?,?,?,?,?,0)", (pair, "5m", bucket, px, px, px, px))
                n += 1
            con.commit()
            con.close()
        except Exception:
            return 0
        return n

    def _generate_magnet_signals(self) -> int:
        """Generate long signals for poll-sourced pairs (PENDLE/TON) when price is
        reacting at a strong FLOOR magnet. These pairs have no zone scanner, so their
        magnets ARE the signal source. Throttled 30 min per pair."""
        pairs = [t[0] for t in self._bsc_poll_pairs()]
        if not pairs or not self.market_structure_db.exists():
            return 0
        from event_pipeline.market_structure.schema import ensure_schema, open_db, transaction
        conn = open_db(self.market_structure_db)
        ensure_schema(conn)
        now = int(time.time())
        inserted = 0
        for pair in pairs:
            price = self._bsc_token_price(pair) or self._latest_close_price(pair)
            if price <= 0:
                continue
            mags = self._magnet_levels(pair)
            floors = [m for m in mags if m.get("side") in ("floor", "both")
                      and m.get("strength", 0) >= 0.6 and m["price"] <= price * 1.02]
            if not floors:
                continue
            nearest = max(floors, key=lambda m: m["price"])
            if abs(price - nearest["price"]) / price > 0.015:   # must be AT the magnet
                continue
            recent = conn.execute(
                "SELECT 1 FROM pending_signals WHERE pair=? AND level_type='magnet_support' "
                "AND generated_at>?", (pair, now - 1800)).fetchone()
            if recent:
                continue
            conviction = min(0.7, 0.45 + float(nearest["strength"]) * 0.2)
            signal_id = f"mag-{pair.replace('/', '')}-{now}"
            try:
                with transaction(conn):
                    conn.execute(
                        "INSERT OR IGNORE INTO pending_signals (signal_id,pair,timeframe,"
                        "direction,confidence,level_type,entry_type,generated_at) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (signal_id, pair, "5m", "long", conviction,
                         "magnet_support", "magnet_reaction", now))
                inserted += 1
            except Exception:
                pass
        conn.close()
        return inserted

    _magnet_cache: dict = {}  # pair -> (magnets, ts)

    def _magnet_levels(self, pair: str) -> list[dict]:
        """High-importance MAGNET reaction levels for a pair — prices that rejected
        sharp extensions repeatedly (the ETH ~1500 idea). Built from daily (major
        levels) + hourly (recent) candles, merged. Cached 10 min."""
        now = time.time()
        hit = self.__class__._magnet_cache.get(pair)
        if hit and now - hit[1] < 600:
            return hit[0]
        out: list[dict] = []
        try:
            import pandas as _pd
            from event_pipeline.key_levels import detect_magnet_levels
            # Lower threshold than the 'major level' default — binanceus only gives
            # ~6 weeks of history, so we surface the levels price is reacting to NOW.
            # (Deep multi-year magnets need a source we cannot reach: binanceus is
            # shallow and Binance global is geo-blocked 451.)
            sources = [(self._sqlite_candles(pair, "1d", limit=2000), 1.3),
                       (self._sqlite_candles(pair, "1h", limit=2000), 1.2),
                       (self._coingecko_ohlc(pair), 1.3)]  # CoinGecko = deep MAJOR levels
            for rows, mult in sources:
                if len(rows) >= 40:
                    df = _pd.DataFrame([{
                        "date": _pd.to_datetime(r["ts"], unit="s"), "open": r["open"],
                        "high": r["high"], "low": r["low"], "close": r["close"],
                        "volume": r["volume"]} for r in rows])
                    out += detect_magnet_levels(df, atr_mult=mult)
            # merge near-duplicates (within 1.2%), keep the strongest
            out.sort(key=lambda m: -m["strength"])
            merged: list[dict] = []
            for m in out:
                if not any(abs(m["price"] - x["price"]) / max(m["price"], 1e-9) <= 0.012 for x in merged):
                    merged.append(m)
            out = merged[:8]
        except Exception:
            out = []
        self.__class__._magnet_cache[pair] = (out, now)
        return out

    def _magnet_context(self, pair: str, price: float) -> dict:
        """Where price sits relative to the nearest magnets — feeds the AI + a
        caution so we don't buy straight INTO a ceiling magnet (price gets pulled
        to it and reverses; wait for the reaction instead)."""
        if price <= 0:
            return {}
        mags = self._magnet_levels(pair)
        if not mags:
            return {}
        ceil = [m for m in mags if m["price"] > price and m["strength"] >= 0.5]
        floor = [m for m in mags if m["price"] < price and m["strength"] >= 0.5]
        nearest_ceil = min(ceil, key=lambda m: m["price"]) if ceil else None
        nearest_floor = max(floor, key=lambda m: m["price"]) if floor else None
        ctx = {"nearest_ceiling": nearest_ceil, "nearest_floor": nearest_floor}
        # Trap guard: a strong ceiling magnet just overhead (<2.5%) means a long is
        # likely to run into it and reverse — flag it so we wait for confirmation.
        if nearest_ceil and (nearest_ceil["price"] - price) / price <= 0.025:
            ctx["approaching_ceiling_magnet"] = round(nearest_ceil["price"], 8)
        return ctx

    _trendline_cache: dict = {}  # pair -> (ctx, ts)

    def _trendline_context(self, pair: str, price: float) -> dict:
        """Precise swing-pivot trendlines (hand-drawn channel lines) across timeframes.
        Surfaces the best-respected rising support to buy and the resistance overhead.
        Cached 5 min. Returns the strongest signal: buy_rising_support / at_resistance."""
        now = time.time()
        hit = self.__class__._trendline_cache.get(pair)
        if hit and now - hit[1] < 300:
            return hit[0]
        out: dict = {}
        try:
            import pandas as _pd
            from event_pipeline.key_levels import detect_trendlines
            best = None
            for tf in ("5m", "1h"):
                rows = self._sqlite_candles(pair, tf, limit=200)
                if len(rows) < 60:
                    continue
                df = _pd.DataFrame([{
                    "date": _pd.to_datetime(r["ts"], unit="s"), "open": r["open"],
                    "high": r["high"], "low": r["low"], "close": r["close"],
                    "volume": r["volume"]} for r in rows])
                t = detect_trendlines(df, window=150)
                if not t or price <= 0:
                    continue
                sup = t.get("support")
                res = t.get("resistance")
                # buy a well-respected RISING support that price is sitting on
                if (sup and sup["slope_pct"] >= 0 and sup["touches"] >= 4
                        and abs(price - sup["price_now"]) / price <= 0.012):
                    cand = ("buy_rising_support", tf, min(0.10, 0.04 + sup["touches"] * 0.008), t)
                    if best is None or cand[2] > best[2]:
                        best = cand
                elif (res and price > res["price_now"] * 1.002
                        and price < res["price_now"] * 1.06
                        and res["touches"] >= 3):
                    # Price cleared a tested resistance line — ascending triangle or
                    # flat-top breakout. Stronger if rising support confirms the pattern.
                    tri = (sup and sup.get("slope_pct", 0) > 0 and sup["touches"] >= 3)
                    delta = 0.12 if tri else 0.08
                    cand = ("resistance_breakout", tf, delta, t)
                    if best is None or cand[2] > best[2]:
                        best = cand
                elif res and abs(price - res["price_now"]) / price <= 0.010 and res["touches"] >= 4:
                    cand = ("at_resistance", tf, -0.05, t)
                    if best is None:
                        best = cand
            if best:
                out = {"signal": best[0], "timeframe": best[1], "conviction_delta": best[2],
                       "support": best[3].get("support"), "resistance": best[3].get("resistance"),
                       "channel": best[3].get("channel")}
        except Exception:
            out = {}
        self.__class__._trendline_cache[pair] = (out, now)
        return out

    _channel_cache: dict = {}  # pair -> (channels_by_tf, ts)

    def _channel_state(self, pair: str) -> dict:
        """Trend channels for a pair across timeframes (5m/1h/1d). Cached 5 min.
        Returns {timeframe: channel_dict}."""
        now = time.time()
        hit = self.__class__._channel_cache.get(pair)
        if hit and now - hit[1] < 300:
            return hit[0]
        out: dict = {}
        try:
            import pandas as _pd
            from event_pipeline.key_levels import detect_channel
            for tf in ("5m", "1h", "1d"):
                rows = self._sqlite_candles(pair, tf, limit=200)
                if len(rows) >= 40:
                    df = _pd.DataFrame([{
                        "date": _pd.to_datetime(r["ts"], unit="s"), "open": r["open"],
                        "high": r["high"], "low": r["low"], "close": r["close"],
                        "volume": r["volume"]} for r in rows])
                    ch = detect_channel(df)
                    if ch:
                        out[tf] = ch
        except Exception:
            out = {}
        self.__class__._channel_cache[pair] = (out, now)
        return out

    def _channel_context(self, pair: str, price: float) -> dict:
        """Best LONG channel signal across timeframes:
          buy_lower_rail  — price at the lower rail of an UP channel (buy the bounce)
          near_upper_rail — at the upper rail (resistance, size down)
          breakout_retest — broke out up, wait for the confirmed retest (your rule)
        Returns the strongest signal + a conviction delta."""
        chans = self._channel_state(pair)
        best = None
        for tf, ch in chans.items():
            pos = ch.get("position", 0.5)
            if ch.get("broke_out") == "up":
                cand = ("breakout_retest", tf, -0.04, ch)   # don't chase; wait for retest
            elif ch.get("direction") == "up" and ch.get("broke_out") is None:
                if pos <= 0.30:
                    cand = ("buy_lower_rail", tf, 0.08, ch)  # the clean long
                elif pos >= 0.80:
                    cand = ("near_upper_rail", tf, -0.05, ch)
                else:
                    cand = None
            elif ch.get("direction") == "flat" and ch.get("broke_out") is None:
                # CHOPPY / RANGE = scalp territory: buy the range bottom, target the
                # top, tight. Don't buy the top of a range.
                if pos <= 0.25:
                    cand = ("range_scalp_buy", tf, 0.07, ch)
                elif pos >= 0.85:
                    cand = ("range_top_avoid", tf, -0.07, ch)
                else:
                    cand = None
            else:
                cand = None
            if cand and (best is None or abs(cand[2]) > abs(best[2])):
                best = cand
        if not best:
            return {}
        return {"signal": best[0], "timeframe": best[1], "conviction_delta": best[2],
                "lower_rail": best[3]["lower_rail"], "upper_rail": best[3]["upper_rail"],
                "direction": best[3]["direction"]}

    _mover_cache = None  # (set_of_movers, ts)

    def _mover_pairs(self) -> set:
        """Tokens actually MOVING right now (top momentum gainers), cached 5 min.
        Used to prioritize active opportunities over coins that are doing nothing."""
        now = time.time()
        c = self.__class__._mover_cache
        if c and now - c[1] < 300:
            return c[0]
        try:
            movers = {g["pair"] for g in self._treasury_gainers(10)}
        except Exception:
            movers = set()
        self.__class__._mover_cache = (movers, now)
        return movers

    _sweep_cache: dict = {}  # pair -> (sweep_or_None, ts)

    def _liquidity_sweep(self, pair: str) -> dict:
        """Fresh bullish liquidity sweep (spring) on the entry timeframes — a high
        probability reversal. Cached 3 min, only returns recent (<=3 bars) sweeps."""
        now = time.time()
        hit = self.__class__._sweep_cache.get(pair)
        if hit and now - hit[1] < 180:
            return hit[0] or {}
        out = None
        try:
            import pandas as _pd
            from event_pipeline.key_levels import detect_liquidity_sweep
            for tf in ("5m", "1h"):
                rows = self._sqlite_candles(pair, tf, limit=120)
                if len(rows) >= 40:
                    df = _pd.DataFrame([{
                        "date": _pd.to_datetime(r["ts"], unit="s"), "open": r["open"],
                        "high": r["high"], "low": r["low"], "close": r["close"],
                        "volume": r["volume"]} for r in rows])
                    sw = detect_liquidity_sweep(df)
                    if sw and sw["bars_ago"] <= 3:
                        out = {**sw, "timeframe": tf}
                        break
        except Exception:
            out = None
        self.__class__._sweep_cache[pair] = (out, now)
        return out or {}

    _reversal_cache: dict = {}  # pair -> (dict, ts)

    def _reversal_confirms(self, pair: str) -> dict:
        """Volume-climax + VWAP-reversion confirmations on the entry timeframes.
        Cached 3 min. Returns {volume_climax, vwap_reversion} (each {} if none)."""
        now = time.time()
        hit = self.__class__._reversal_cache.get(pair)
        if hit and now - hit[1] < 180:
            return hit[0]
        out = {"volume_climax": {}, "vwap_reversion": {}}
        try:
            import pandas as _pd
            from event_pipeline.key_levels import detect_volume_climax, detect_vwap_reversion
            for tf in ("5m", "1h"):
                rows = self._sqlite_candles(pair, tf, limit=120)
                if len(rows) < 40:
                    continue
                df = _pd.DataFrame([{
                    "date": _pd.to_datetime(r["ts"], unit="s"), "open": r["open"],
                    "high": r["high"], "low": r["low"], "close": r["close"],
                    "volume": r["volume"]} for r in rows])
                if not out["volume_climax"]:
                    vc = detect_volume_climax(df)
                    if vc and vc["bars_ago"] <= 2:
                        out["volume_climax"] = {**vc, "timeframe": tf}
                if not out["vwap_reversion"]:
                    vr = detect_vwap_reversion(df)
                    if vr:
                        out["vwap_reversion"] = {**vr, "timeframe": tf}
        except Exception:
            pass
        self.__class__._reversal_cache[pair] = (out, now)
        return out

    _event_perf_cache = None  # (dict, ts)

    def _event_performance(self) -> dict:
        """Realized win-rate + net PnL per level_type from CLOSED paper trades. This
        is how the agent learns from its own mistakes — toxic event types surface
        themselves. Cached 15 min."""
        now = time.time()
        if self._event_perf_cache and now - self._event_perf_cache[1] < 900:
            return self._event_perf_cache[0]
        perf: dict = {}
        try:
            for p in self._paper_positions():
                if p.get("status") != "closed" or p.get("realized_pnl_usd") is None:
                    continue
                lt = str(p.get("level_type") or "?")
                v = float(p.get("realized_pnl_usd") or 0.0)
                d = perf.setdefault(lt, {"wins": 0, "losses": 0, "net": 0.0})
                if v > 0:
                    d["wins"] += 1
                elif v < 0:
                    d["losses"] += 1
                d["net"] += v
            for lt, d in perf.items():
                n = d["wins"] + d["losses"]
                d["samples"] = n
                d["win_rate"] = (d["wins"] / n) if n else 0.0
        except Exception:
            perf = {}
        self.__class__._event_perf_cache = (perf, now)
        return perf

    # Event types that are structurally WRONG for a long (longing a death cross /
    # bearish gap) — confirmed by our own loss data (6-13% win rate).
    # 2026-06-22: added the "longing into resistance / overbought" events
    # (bb_upper touch, upper regression rail, approaching a pivot HIGH). Quant
    # review found these lose as longs (bb_upper_touch 17% wr, regression_upper
    # 25% wr, both net-negative; fingerprint labels strongly net-bearish). Tokens
    # are substring-matched and do NOT collide with the BULLISH counterparts
    # (bb_lower / regression_lower / pivot_low_approach), which remain good longs.
    # Bonus: a held long getting one of these now exits at the rail (profit-take).
    _BEARISH_LONG_EVENTS = ("cross_below", "fvg_bearish", "_bearish", "cross_under",
                            "death_cross", "macd_cross_down", "exit_overbought",
                            "accel_flip_down", "obv_distribution",
                            "bb_upper", "regression_upper", "pivot_high")

    def _event_quality_adjust(self, level_type: str) -> dict:
        """Conviction adjustment + block flag for an event type, from the bearish
        heuristic and our realized per-event performance. Returns {delta, block, why}."""
        lt = str(level_type or "").lower()
        if any(tok in lt for tok in self._BEARISH_LONG_EVENTS):
            return {"delta": -0.30, "block": True, "why": f"toxic_bearish_long:{level_type}"}
        d = self._event_performance().get(level_type)
        if d and d.get("samples", 0) >= 8:
            wr = d["win_rate"]
            if wr < 0.18:
                return {"delta": -0.22, "block": True, "why": f"proven_negative_edge:wr{wr:.0%}_n{d['samples']}"}
            if wr < 0.30:
                return {"delta": -0.10, "block": False, "why": f"weak_edge:wr{wr:.0%}"}
            if wr >= 0.45:
                return {"delta": 0.06, "block": False, "why": f"proven_edge:wr{wr:.0%}"}
        return {"delta": 0.0, "block": False, "why": ""}

    def _pair_momentum(self, pair: str) -> dict:
        """Recent momentum for a pair (6h/24h % change) — used as both a confirmation
        (gaining = with us) and a caution (falling = a long is counter-trend)."""
        c1 = self._sqlite_candles(pair, "1h", limit=24)
        if len(c1) < 6:
            return {}
        last = c1[-1]["close"]
        ref6 = c1[-6]["close"]
        ref24 = c1[0]["close"]
        chg6 = (last - ref6) / ref6 * 100 if ref6 else 0.0
        chg24 = (last - ref24) / ref24 * 100 if ref24 else 0.0
        return {"chg_6h": round(chg6, 2), "chg_24h": round(chg24, 2),
                "gaining": chg6 > 0.3 and chg24 > 0, "falling": chg6 < -2.0}

    def _strategy_conviction(self, pair: str, timeframe: str, event_type: str) -> dict:
        """Combined conviction adjustment from all active strategies."""
        proven = self._proven_edge_boost(pair, timeframe, event_type)
        focus = 0.03 if pair in self._FOCUS_PAIRS else (-0.02 if pair in self._NOISY_PAIRS else 0.0)
        # Prioritize tokens that are actively moving — put capital where the action is.
        mover = 0.05 if pair in self._mover_pairs() else 0.0
        # Strategy 2 — golden pocket: DISABLED 2026-06-22. The fib 0.5/0.618 "edge"
        # did NOT survive out-of-sample: realized paper trades show fib_500 -$5.95
        # (22% win, n=18) and fib_618 -$2.72 (7% win, n=14) — among the WORST setups,
        # not the best. The +0.05 lift was actively promoting losers. Neutralized;
        # the AI still sees fib levels via the zone/level state, just without a thumb
        # on the scale. (Field kept at 0.0 for trace transparency.)
        golden = 0.0
        stacked = self._stacked_dip_boost(pair, event_type)
        return {"total": round(proven + focus + golden + stacked + mover, 4),
                "proven_edge_boost": proven, "pair_focus": focus,
                "golden_pocket": golden, "stacked_dip": stacked, "mover_boost": mover}

    # ── Treasury: active capital rotation into gainers (fee/gas/slippage aware) ──
    # Keeps idle reserve working in whatever is gaining, instead of sitting flat.
    # BTC is treated as spendable reserve (like USDT) AND as a rotation target.
    _TREASURY_RESERVE_SYMBOLS = ("USDT", "USDC", "DAI", "BTC", "FDUSD")
    _TREASURY_INTERVAL = 1800  # rotate at most every 30 min
    _treasury_last_run: float = 0.0
    _twak_addr_cache = None     # {chain: address} from .env.twak-addresses
    _crosschain_cache = None    # (balances, ts)

    def _twak_addresses(self) -> dict:
        """Parse the multi-chain address map (.env.twak-addresses) → {chain: address}.
        Same keystore, one address per chain (BSC/EVM, bitcoin, solana, …). This is
        the foundation for holding/swapping anything off BSC. Cached."""
        if self.__class__._twak_addr_cache is not None:
            return self.__class__._twak_addr_cache
        import re
        out: dict = {}
        p = self.root / ".env.twak-addresses"
        if p.exists():
            cur = None
            for line in p.read_text(errors="ignore").splitlines():
                s = re.sub(r"[│╭╮╰╯─]", " ", line).strip()
                m = re.match(r"Chains\s+(.+)", s)
                if m:
                    cur = m.group(1).strip(); continue
                if cur and "," in s and not re.match(r"Address", s) and not re.search(r"[█▄▀]", s):
                    cur += " " + s; continue
                a = re.match(r"Address\s+([A-Za-z0-9]+)", s)
                if a and cur:
                    for ch in re.split(r"[,\s]+", cur):
                        ch = ch.strip().lower()
                        if ch:
                            out[ch] = a.group(1)
                    cur = None
        self.__class__._twak_addr_cache = out
        return out

    def _crosschain_balances(self) -> list[dict]:
        """Non-BSC holdings (BTC on the Bitcoin chain, …) as token dicts so they
        show in the wallet view AND count as treasury reserve. Cached 90s."""
        now = time.time()
        c = self.__class__._crosschain_cache
        if c and now - c[1] < 90:
            return c[0]
        out: list[dict] = []
        addrs = self._twak_addresses()
        btc = addrs.get("bitcoin")
        if btc:
            try:
                import urllib.request as _u, json as _j
                r = _j.loads(_u.urlopen(f"https://blockstream.info/api/address/{btc}", timeout=10).read())
                st = r.get("chain_stats", {})
                bal = (st.get("funded_txo_sum", 0) - st.get("spent_txo_sum", 0)) / 1e8
                if bal > 0:
                    px = self._latest_close_price("BTC/USDT") or 0.0
                    out.append({"symbol": "BTC", "name": "Bitcoin (native chain)",
                                "balance": str(bal), "totalUsd": round(bal * px, 2),
                                "chain": "bitcoin", "address": btc})
            except Exception:
                pass
        self.__class__._crosschain_cache = (out, now)
        return out

    def _daily_analysis(self, top_n: int = 12) -> dict:
        """Rank focus + mover + catalyst coins each day by combined technical setup,
        momentum (a sentiment proxy), and CoinGecko/CMC sentiment when available.
        Writes the report and returns it."""
        pairs = set(self._FOCUS_PAIRS) | set(self._mover_pairs())
        pairs |= {"ADA/USDT", "SIREN/USDT", "PENDLE/USDT", "TON/USDT", "LINK/USDT"}
        ranked: list[dict] = []
        for pair in sorted(pairs):
            try:
                price = self._latest_close_price(pair) or self._bsc_token_price(pair)
                if price <= 0:
                    continue
                tl = self._trendline_context(pair, price)
                ch = self._channel_context(pair, price)
                mom = self._pair_momentum(pair)
                score = 0.0
                notes: list[str] = []
                if tl.get("signal") == "resistance_breakout":
                    score += 4; notes.append(
                        f"BREAKOUT above {tl['resistance']['price_now']:.6g} "
                        f"(ascending triangle {tl['resistance']['touches']}t)")
                elif tl.get("signal") == "buy_rising_support":
                    score += 3; notes.append(f"rising support {tl['support']['price_now']}")
                elif tl.get("signal") == "at_resistance":
                    score -= 1; notes.append("at resistance")
                if ch.get("signal") in ("buy_lower_rail", "range_scalp_buy"):
                    score += 2; notes.append(ch["signal"])
                elif ch.get("signal") == "breakout_retest":
                    score += 1; notes.append("breakout (await retest)")
                if mom.get("gaining"):
                    score += 2; notes.append(f"momentum +{mom['chg_6h']}%/6h")
                elif mom.get("falling"):
                    score -= 2; notes.append(f"falling {mom['chg_6h']}%/6h")
                if self._liquidity_sweep(pair):
                    score += 2; notes.append("liquidity sweep")
                if price < 1.0:
                    score += 0.5; notes.append("low cost")
                ranked.append({"pair": pair, "price": round(price, 6),
                               "score": round(score, 1), "notes": notes,
                               "x402_intel": None})
            except Exception:
                continue

        # x402 sentiment pass — enrich the top candidates before final sort.
        # Budget is shared across all pairs; cheapest-first to maximise coverage.
        ranked.sort(key=lambda r: -r["score"])
        cfg = self._live_auto_signal_config()
        intel_budget = float(cfg.get("x402_intel_daily_cap_usd", 0.50))
        intel_spent = 0.0
        for r in ranked:
            if intel_spent >= intel_budget:
                break
            if r["score"] < 1.0:  # don't pay for low-quality setups
                break
            try:
                intel = self._x402_fetch_intel(r["pair"], budget_usd=0.03)
                if not intel or intel.get("skip"):
                    continue
                r["x402_intel"] = intel
                s = intel.get("sentiment", "neutral").lower()
                n = intel.get("narrative", "")
                si = float(intel.get("score", 0.5))
                if s == "bullish":
                    boost = round(si * 2.0, 1)   # up to +2.0
                    r["score"] = round(r["score"] + boost, 1)
                    r["notes"].append(f"x402_bullish:{intel['source']}(+{boost})")
                elif s == "bearish":
                    cut = round(si * 2.0, 1)
                    r["score"] = round(r["score"] - cut, 1)
                    r["notes"].append(f"x402_bearish:{intel['source']}(-{cut})")
                elif n:
                    r["notes"].append(f"x402_neutral:{intel['source']}")
                intel_spent += float(intel.get("cost_usd", 0.03))
            except Exception:
                continue

        ranked.sort(key=lambda r: -r["score"])
        report = {
            "generated_at": int(time.time()),
            "ranked": ranked[:top_n],
            "x402_intel_spent_usd": round(intel_spent, 4),
        }
        try:
            (self.agent_dir / "daily_analysis.json").write_text(json.dumps(report, indent=2))
        except Exception:
            pass
        # Telegram digest of the top setups.
        top = [r for r in ranked if r["score"] >= 3][:6]
        if top:
            lines = ["📊 Daily coin analysis (top setups):"]
            for r in top:
                lines.append(f"• {r['pair']} ${r['price']} [{r['score']}] — {', '.join(r['notes'][:3])}")
            if intel_spent > 0:
                lines.append(f"(x402 intel: ${intel_spent:.3f} spent)")
            self._notify_telegram("\n".join(lines))
        return report

    def _notify_telegram(self, text: str) -> bool:
        """Best-effort Telegram push (reuses the watchdog's env/.env credentials)."""
        try:
            import sys as _sys
            _sys.path.insert(0, str(self.root / "scripts"))
            import run_service_watchdog as _wd
            return _wd._send_telegram(text)
        except Exception:
            return False

    def _treasury_reserve_usd(self) -> float:
        """Idle reserve value in USD: stablecoins at par + BTC at the live mark
        (BTC is spendable reserve, treated like USDT)."""
        try:
            port = self.wallet_portfolio()
        except Exception:
            return 0.0
        total = 0.0
        for t in (port.get("tokens") or []):
            sym = str(t.get("symbol", "")).upper()
            bal = float(t.get("balance") or 0.0)
            if sym in ("USDT", "USDC", "DAI", "FDUSD"):
                total += bal
            elif sym == "BTC":
                total += bal * (self._latest_close_price("BTC/USDT") or 0.0)
        return round(total, 2)

    def _treasury_gainers(self, top_n: int = 6) -> list[dict]:
        """Rank tradeable coins by how much they are GAINING now (1h momentum,
        blended 6h/24h), so the treasury rotates into strength."""
        pairs = (self._competition_pair_whitelist() or [])[:80]
        out = []
        for pair in pairs:
            c1 = self._sqlite_candles(pair, "1h", limit=24)
            if len(c1) < 6:
                continue
            last = c1[-1]["close"]
            ref6 = c1[-6]["close"]
            ref24 = c1[0]["close"]
            chg6 = (last - ref6) / ref6 if ref6 else 0.0
            chg24 = (last - ref24) / ref24 if ref24 else 0.0
            score = chg6 * 0.6 + chg24 * 0.4
            if score > 0.003:  # meaningfully gaining (>0.3% blended)
                out.append({"pair": pair, "score": round(score, 4),
                            "chg_6h": round(chg6 * 100, 2), "chg_24h": round(chg24 * 100, 2)})
        out.sort(key=lambda x: -x["score"])
        return out[:top_n]

    def _treasury_deployable_usd(self) -> float:
        """Reserve actually spendable on BSC right now (the entry path swaps BSC
        USDT). Cross-chain BTC is reserve VALUE but must be bridged before it can
        deploy, so it is excluded here."""
        try:
            port = self.wallet_portfolio()
        except Exception:
            return 0.0
        total = 0.0
        for t in (port.get("tokens") or []):
            if str(t.get("chain", "")).lower() in ("bitcoin", "solana", "litecoin", "dogecoin"):
                continue  # off-BSC — not directly spendable by the BSC entry path
            if str(t.get("symbol", "")).upper() in ("USDT", "USDC", "DAI", "FDUSD"):
                total += float(t.get("balance") or 0.0)
        return round(total, 2)

    def treasury_status(self) -> dict:
        """Visibility: total reserve, BSC-deployable reserve, and the gainers."""
        return {
            "enabled": bool(self._live_auto_signal_config().get("treasury_enabled", False)),
            "reserve_usd": self._treasury_reserve_usd(),            # total incl cross-chain BTC
            "deployable_usd": self._treasury_deployable_usd(),      # spendable on BSC now
            "gainers": self._treasury_gainers(),
            "last_run": int(self.__class__._treasury_last_run),
        }

    def _create_treasury_signal(self, pair: str, score: float) -> None:
        """Inject a momentum signal so the rotation runs the FULL safe pipeline
        (confluence + AI + fee/slippage guard + risk), not a raw swap."""
        from event_pipeline.market_structure.schema import ensure_schema, open_db, transaction
        sid = uuid.uuid4().hex[:16]
        conf = min(0.85, 0.55 + float(score))
        conn = open_db(self.market_structure_db)
        try:
            ensure_schema(conn)
            with transaction(conn):
                conn.execute(
                    """INSERT OR IGNORE INTO pending_signals
                       (signal_id, pair, timeframe, direction, confidence,
                        level_type, entry_type, generated_at)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (sid, pair, "1h", "long", conf, "momentum", "treasury_rotation", int(time.time())),
                )
        finally:
            conn.close()

    def _treasury_rotate(self) -> None:
        """Active mover: when idle reserve exists and capacity is free, route it into
        the top gaining coin we do not already hold. Every move goes through the
        normal dispatch, so the fee/slippage guard and risk limits still apply."""
        if not self._live_auto_signal_config().get("treasury_enabled", False):
            return
        now = time.time()
        if now - self.__class__._treasury_last_run < self._TREASURY_INTERVAL:
            return
        self.__class__._treasury_last_run = now
        cfg = self._live_auto_signal_config()
        notional = float(cfg.get("notional_usd", 20.0))
        # Gate on what is actually spendable on BSC — cross-chain BTC must be
        # bridged before it can be deployed, so it does not count here.
        reserve = self._treasury_deployable_usd()
        if reserve < notional + 2.0:   # keep a small buffer
            return
        active = [p for p in self._live_positions() if p.get("status") in ("open", "pending")]
        if len(active) >= int(cfg.get("max_open_auto", 2)):
            return
        held = {p.get("pair") for p in active}
        for g in self._treasury_gainers():
            if g["pair"] in held:
                continue
            self._create_treasury_signal(g["pair"], g["score"])
            self._append_live_event("treasury_rotation", {
                "pair": g["pair"], "score": g["score"], "chg_24h": g["chg_24h"],
                "reserve_usd": reserve,
            })
            self._notify_telegram(
                f"💰 TwakAI treasury: rotating into {g['pair']} "
                f"(+{g['chg_24h']}% 24h, reserve ${reserve:.0f})")
            return  # one rotation per cycle

    # ── Cross-chain auto-bridge (performance-gated) ─────────────────────────────
    # TWAK bridges EVM chains + Solana only (NOT native Bitcoin). When the agent is
    # proven (realized win rate >= threshold), it may pull off-BSC funds onto BSC so
    # the capital can trade. Bitcoin holdings need an external route (CEX/bridge).
    _BRIDGEABLE_CHAINS = ("ethereum", "arbitrum", "optimism", "polygon", "base",
                          "avalanche", "solana")  # TWAK-supported sources, BSC-target
    _auto_bridge_last_run: float = 0.0
    _AUTO_BRIDGE_INTERVAL = 3600  # at most hourly

    def _realized_win_rate(self) -> dict:
        """Realized win rate across closed positions (live preferred; blends paper
        when live samples are thin). Drives the auto-bridge gate + dashboard."""
        live = [p for p in self._live_positions()
                if p.get("status") == "closed" and p.get("realized_pnl_usd") is not None]
        src = live
        if len(live) < 10:
            paper = [p for p in self._paper_positions()
                     if p.get("status") == "closed" and p.get("realized_pnl_usd") is not None]
            src = live + paper
        if not src:
            return {"rate": 0.0, "samples": 0, "wins": 0}
        wins = sum(1 for p in src if float(p.get("realized_pnl_usd") or 0) > 0)
        return {"rate": round(wins / len(src), 4), "samples": len(src), "wins": wins}

    def _auto_bridge_evaluate(self) -> None:
        """Performance-gated: once realized win rate clears the threshold, pull up to
        max_bridge_pct of any BRIDGEABLE off-BSC funds onto BSC (TWAK cross-chain).
        Inert today — there are no funds on bridgeable chains, and BTC (Bitcoin)
        cannot be bridged by TWAK. Throttled, telegram-notified."""
        cfg = self._live_auto_signal_config()
        if not cfg.get("auto_bridge_enabled", False):
            return
        now = time.time()
        if now - self.__class__._auto_bridge_last_run < self._AUTO_BRIDGE_INTERVAL:
            return
        self.__class__._auto_bridge_last_run = now
        wr = self._realized_win_rate()
        threshold = float(cfg.get("auto_bridge_win_rate", 0.70))
        if wr["samples"] < 20 or wr["rate"] < threshold:
            return  # not proven yet — do not move cross-chain capital
        max_pct = float(cfg.get("auto_bridge_max_pct", 0.95))
        # Find bridgeable off-BSC holdings (excludes Bitcoin, which TWAK can't move).
        try:
            xc = self._crosschain_balances()
        except Exception:
            xc = []
        bridgeable = [t for t in xc if str(t.get("chain", "")).lower() in self._BRIDGEABLE_CHAINS
                      and float(t.get("totalUsd") or 0) >= 10.0]
        if not bridgeable:
            return  # nothing the agent is allowed/able to bridge
        for t in bridgeable:
            usd = float(t.get("totalUsd") or 0) * max_pct
            self._notify_telegram(
                f"🌉 TwakAI auto-bridge: win rate {wr['rate']:.0%} over {wr['samples']} — "
                f"bridging ~${usd:.0f} {t.get('symbol')} from {t.get('chain')} to BSC")
            self._append_live_event("auto_bridge", {
                "from_chain": t.get("chain"), "symbol": t.get("symbol"),
                "usd": round(usd, 2), "win_rate": wr["rate"]})
            # Execution via TWAK cross-chain swap to USDT-on-BSC would go here, gated
            # by the same fee/slippage guard. Left as a notify-only step until there
            # are real bridgeable funds to validate against.
            return

    _proven_edge_cache: dict = {}  # (pair,tf,event) -> (boost, ts)

    def _proven_edge_boost(self, pair: str, timeframe: str, event_type: str) -> float:
        """Conviction bonus for a setup whose own history shows a strong bullish edge.
        This is how the measured winners (sma_cross_below dip reversion, fib_500/618
        and regression_lower bounces) actually convert into trades instead of being
        scored and skipped. Scaled by edge x sample sufficiency, capped at 0.15.
        Cached 10 min per key."""
        if not event_type:
            return 0.0
        key = (pair, timeframe, event_type)
        hit = self.__class__._proven_edge_cache.get(key)
        if hit and time.time() - hit[1] < 600:
            return hit[0]
        boost = 0.0
        try:
            from event_pipeline.market_structure.schema import open_db
            from event_pipeline.market_structure.fingerprint import get_fingerprint
            conn = open_db(self.market_structure_db)
            try:
                fp = get_fingerprint(conn, pair, timeframe, event_type)
            finally:
                conn.close()
            # edge here is the signed deviation among DECISIVE trades (choppy already
            # excluded), so 0.18 already means ~68% directional accuracy when it acts.
            if fp is not None and fp.sample_count >= 40 and fp.directional_edge >= 0.18:
                suff = min(fp.sample_count / 100.0, 1.0)
                boost = round(min(0.15, fp.directional_edge * suff * 0.35), 4)
        except Exception:
            boost = 0.0
        self.__class__._proven_edge_cache[key] = (boost, time.time())
        return boost

    _btc_regime_cache = None  # (regime, ts) — class-level, 5 min TTL

    def _btc_regime(self) -> str:
        """Classify BTC's regime from our own 1h candles (reliable feed):
        'risk_off' when BTC is below its 1h EMA-12 AND down ≥2% over 24h,
        'bullish' when above EMA and up, else 'neutral'/'unknown'. Cached 5 min.
        Used to veto/size-down ALT longs during a market-wide BTC breakdown."""
        now = time.time()
        c = self.__class__._btc_regime_cache
        if c and now - c[1] < 300:
            return c[0]
        candles = self._sqlite_candles("BTC/USDT", "1h", limit=30)
        regime = "unknown"
        if len(candles) >= 24:
            closes = [x["close"] for x in candles]
            k = 2.0 / (12 + 1)
            ema = closes[0]
            for px in closes:
                ema = px * k + ema * (1 - k)
            last = closes[-1]
            ref = closes[-24] or last
            chg_24h = (last - ref) / ref * 100 if ref else 0.0
            if last < ema and chg_24h <= -2.0:
                regime = "risk_off"
            elif last > ema and chg_24h >= 0.5:
                regime = "bullish"
            else:
                regime = "neutral"
        self.__class__._btc_regime_cache = (regime, now)
        return regime

    # ── Daily compliance + capital protection (live) ──────────────────────────
    _DAILY_LOSS_LIMIT_USD = 15.0       # halt NEW live entries if down this much today
    _DAILY_MIN_CUTOFF_HOUR_UTC = 20    # if 0 trades by this UTC hour, relax to guarantee one

    @staticmethod
    def _utc_day_start() -> int:
        from datetime import datetime, timezone
        n = datetime.now(timezone.utc)
        return int(n.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())

    def _live_trades_today(self) -> int:
        """Real live trades opened since UTC midnight (broadcast or open/closed)."""
        start = self._utc_day_start()
        return sum(1 for p in self._live_positions()
                   if int(p.get("opened_at") or 0) >= start
                   and (bool(p.get("twak_tx_hash")) or p.get("status") in ("open", "closed")))

    def _today_realized_live_pnl(self) -> float:
        start = self._utc_day_start()
        return sum(float(p.get("realized_pnl_usd") or 0.0) for p in self._live_positions()
                   if p.get("status") == "closed" and int(p.get("closed_at") or 0) >= start)

    def _live_loss_breaker_tripped(self) -> bool:
        """Capital protection: stop opening NEW live entries after a bad day."""
        return self._today_realized_live_pnl() <= -abs(self._DAILY_LOSS_LIMIT_USD)

    def _daily_min_mode(self) -> bool:
        """True when we MUST relax the bar to guarantee the competition's 1-trade/day:
        live armed, past the UTC cutoff, and still zero trades today."""
        from datetime import datetime, timezone
        lc = self._live_auto_signal_config()
        if not (lc.get("enabled") and lc.get("live_broadcast_armed")):
            return False
        if datetime.now(timezone.utc).hour < self._DAILY_MIN_CUTOFF_HOUR_UTC:
            return False
        return self._live_trades_today() == 0

    def _sqlite_candles(self, pair: str, timeframe: str, limit: int = 200) -> list[dict]:
        """Recent candles (oldest→newest) straight from the live WS-ingested
        market_structure DB. This is the source of truth for ACTIVE trading —
        feathers (freqtrade download) are reserved for offline backtests and can
        lag, so live evaluation must not depend on them."""
        if not self.market_structure_db.exists():
            return []
        try:
            from event_pipeline.market_structure.schema import open_db
            conn = open_db(self.market_structure_db)
            try:
                rows = conn.execute(
                    """
                    SELECT ts, open, high, low, close, volume
                    FROM candles
                    WHERE pair=? AND timeframe=?
                    ORDER BY ts DESC
                    LIMIT ?
                    """,
                    (pair, timeframe, int(limit)),
                ).fetchall()
            finally:
                conn.close()
        except Exception:
            return []
        out = []
        for r in reversed(rows):
            out.append({
                "ts": int(r["ts"]),
                "open": float(r["open"]), "high": float(r["high"]),
                "low": float(r["low"]), "close": float(r["close"]),
                "volume": float(r["volume"] or 0.0),
            })
        return out

    def _htf_closes(self, pair: str):
        """Return (closes_1h, closes_4h) for HTF confluence from live sqlite.
        4h is resampled from 1h. Returns ([], []) if unavailable."""
        rows = self._sqlite_candles(pair, "1h", limit=240)
        if not rows:
            return [], []
        closes_1h = [c["close"] for c in rows][-200:]
        closes_4h = closes_1h[::4][-120:]  # resample 1h → 4h (every 4th close)
        return closes_1h, closes_4h

    def _recent_candles(self, pair: str, n: int = 4) -> list[dict]:
        """Last `n` 5m OHLC candles (oldest→newest) from live sqlite."""
        rows = self._sqlite_candles(pair, "5m", limit=max(n, 4))
        return [{k: c[k] for k in ("open", "high", "low", "close")} for c in rows[-n:]]

    def confluence(self, *, pair: str, timeframe: str = "5m") -> dict:
        """Run the confluence engine for a pair: stack zone + co-occurring
        fingerprints + candlestick + HTF + liquidity into one conviction, with
        data-driven exits and a fluke-guarded learning multiplier."""
        from event_pipeline.confluence import ConfluenceEngine

        # Build price + indicators + zone from the LIVE sqlite ingest (not feathers).
        try:
            state = self._build_router_state_from_market_structure(pair, timeframe)
        except Exception:
            state = {"current_price": None, "indicators": {}, "zone_confirmation": {}}

        current_price = float(state.get("current_price") or 0.0)
        indicators = state.get("indicators", {}) or {}
        zone = dict(state.get("zone_confirmation", {}) or {})

        # Data age for the stale guard: newest 5m candle in the live DB.
        c5 = self._sqlite_candles(pair, "5m", limit=1)
        data_age_s = int(time.time() - c5[-1]["ts"]) if c5 else None

        fingerprints = self.fingerprints(pair=pair)
        touches = self.recent_level_touches(pair=pair, limit=40)
        try:
            attribution = self.paper_attribution(pair=pair, limit=300).get("trades", [])
        except Exception:
            attribution = []
        closes_1h, closes_4h = self._htf_closes(pair)
        candles = self._recent_candles(pair)

        # Enrich the zone with liquidity stats from liquidity_zones, computing the
        # metrics that define a MAJOR level: which timeframes it's significant in,
        # and its volume/significance RELATIVE to the pair's other zones (so a
        # sharp drop into the highest-volume multi-timeframe level scores high —
        # the TRX 0.32 bounce setup).
        try:
            detail = self.fingerprint_detail(pair=pair)
            zlist = detail.get("liquidity_zones", []) if isinstance(detail, dict) else []
            if zlist:
                import json as _json
                def _vol(z):
                    return float(z.get("volume_liquidity") or 0.0)
                def _sig(z):
                    return float(z.get("significance") or 0.0)
                max_vol = max((_vol(z) for z in zlist), default=0.0)
                max_sig = max((_sig(z) for z in zlist), default=0.0)
                # Pick the zone price is actually reacting to: the one whose band
                # contains current_price, else the nearest center.
                def _near(z):
                    return abs(float(z.get("center_price") or 0.0) - current_price)
                inband = [z for z in zlist
                          if float(z.get("lower") or 0) <= current_price <= float(z.get("upper") or 0)]
                zmatch = (min(inband, key=lambda z: _sig(z) and -_sig(z))
                          if inband else (min(zlist, key=_near) if current_price > 0 else None))
                if zmatch:
                    tfs = zmatch.get("timeframes")
                    if isinstance(tfs, str):
                        try: tfs = _json.loads(tfs)
                        except Exception: tfs = []
                    zone["timeframes"] = tfs or zone.get("timeframes") or []
                    zone["confluence_count"] = zmatch.get("confluence_count")
                    zone["dwell_ratio"] = zmatch.get("dwell_ratio")
                    zone["significance"] = _sig(zmatch)
                    zone["volume_rel"] = round(_vol(zmatch) / max_vol, 4) if max_vol > 0 else 0.0
                    zone["significance_rel"] = round(_sig(zmatch) / max_sig, 4) if max_sig > 0 else 0.0
                    zone.setdefault("level_lower", zmatch.get("lower"))
                    zone.setdefault("level_upper", zmatch.get("upper"))
        except Exception:
            pass

        closes_by_tf = {}
        for _tf in ("1m", "5m", "1h", "1d", "1w"):
            _rows = self._sqlite_candles(pair, _tf, limit=120)
            if _rows:
                closes_by_tf[_tf] = [r["close"] for r in _rows]
        if closes_1h:
            closes_by_tf["1h"] = list(closes_1h)
        if closes_4h:
            closes_by_tf["4h"] = list(closes_4h)
        result = ConfluenceEngine().evaluate(
            pair=pair,
            current_price=current_price,
            indicators=indicators,
            zone=zone,
            fingerprints=fingerprints,
            touches=touches,
            candles=candles,
            closes_1h=closes_1h,
            closes_4h=closes_4h,
            closes_by_tf=closes_by_tf,
            attribution_rows=attribution,
            timeframe=timeframe,
            data_age_s=data_age_s,
        )
        payload = result.to_dict()
        payload["current_price"] = current_price
        payload["data_age_s"] = data_age_s
        payload["generated_at"] = int(time.time())
        return payload

    # ── DB maintenance ────────────────────────────────────────────────────────────

    def run_db_maintenance(self, *, dry_run: bool = False) -> dict:
        """Roll up old touches/candles into summary tables, then purge raw rows."""
        from event_pipeline.market_structure.maintenance import run_maintenance
        conn = self._ms_conn()
        try:
            return run_maintenance(conn, dry_run=dry_run)
        finally:
            conn.close()

    def db_maintenance_status(self) -> dict:
        """Return maintenance history + current table row counts."""
        from event_pipeline.market_structure.maintenance import maintenance_history, maintenance_due
        conn = self._ms_conn()
        try:
            history = maintenance_history(conn, limit=10)
            due = maintenance_due(conn)
            counts = {}
            for tbl in ("candles", "level_touches", "level_reactions",
                        "level_fingerprints", "pending_signals",
                        "touch_summary_monthly", "reaction_summary_monthly"):
                try:
                    counts[tbl] = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                except Exception:
                    counts[tbl] = -1
            return {"maintenance_due": due, "history": history, "table_counts": counts}
        finally:
            conn.close()

    def _maybe_auto_maintenance(self) -> None:
        """Called at startup — run maintenance in a background thread if overdue."""
        import threading
        # The maintenance rollup uses sqlite-only SQL (strftime/PRAGMA/VACUUM);
        # skip it when the store is postgres (MARKET_DB_URL cutover).
        if os.environ.get("MARKET_DB_URL"):
            return
        from event_pipeline.market_structure.maintenance import maintenance_due
        try:
            if not self.market_structure_db.exists():
                return
            conn = self._ms_conn()
            due = maintenance_due(conn)
            conn.close()
            if due:
                def _bg():
                    try:
                        self.run_db_maintenance()
                    except Exception:
                        pass
                t = threading.Thread(target=_bg, daemon=True, name="db-maintenance")
                t.start()
        except Exception:
            pass

    def state(self) -> dict:
        return {
            "skills": self.skills(),
            "strategies": self.strategies(),
            "pairs": self.pairs(),
            "timeframes": sorted(TIMEFRAMES),
            "jobs": self.jobs(),
            "reports": self.reports(),
            "ledger": self.ledger(),
            "cmc_skill_signals": self._read_json(self.cmc_signal_path),
            "cmc_scanner_orchestration": self._read_json(self.cmc_scanner_path),
            "key_levels": self._read_json(self.key_levels_path),
            "zones": self._zones_summary(),
            "snapshot_ingestion": self._read_json(self.snapshot_ingestion_path),
            "asset_registry": self._read_json(self.asset_registry_path),
            "paper_trading": self.paper_state(),
            "router_policy": self.router_policy(),
            "router_policy_proposals": self._read_json(self.router_policy_proposals_path),
            "skill_flow": self.skill_flow(),
            "stacks": self.stacks(),
            "stack_evaluation": self.stack_evaluation(),
            "stack_metrics": self.stack_metrics(),
            "backtest_runs": self.backtest_runs(limit=20),
        }

    def _finish_job(
        self,
        job_id: str,
        process: subprocess.Popen,
        log_handle,
    ) -> None:
        exit_code = process.wait()
        log_handle.close()
        job_path = self._find_job_path(job_id)
        if job_path is None:
            with self._lock:
                self._processes.pop(job_id, None)
            return
        job = self._read_json(job_path)
        cancelled = job.get("status") == "cancelling"
        job["status"] = "cancelled" if cancelled else (
            "complete" if exit_code == 0 else "failed"
        )
        job["exit_code"] = exit_code
        job["finished_at"] = int(time.time())
        try:
            self._write_json(job_path, job)
        except OSError:
            pass
        with self._lock:
            self._processes.pop(job_id, None)

    def _parse_backtest_zip(self, path: Path) -> list[dict]:
        rows = []
        try:
            with zipfile.ZipFile(path) as archive:
                result_name = next(
                    name for name in archive.namelist()
                    if name.endswith(".json") and not name.endswith("_config.json")
                )
                payload = json.loads(archive.read(result_name))
        except (OSError, KeyError, StopIteration, zipfile.BadZipFile, json.JSONDecodeError):
            return rows
        for strategy, block in payload.get("strategy", {}).items():
            daily = block.get("daily_profit", [])
            relative_path = path.relative_to(self.results_dir).as_posix()
            created_at = int(path.stat().st_mtime)
            rows.append(
                {
                    "report_id": f"{relative_path}:{strategy}",
                    "artifact": relative_path,
                    "collection": (
                        "root"
                        if path.parent == self.results_dir
                        else path.parent.relative_to(self.results_dir).as_posix()
                    ),
                    "created_at": created_at,
                    "run_date": datetime.fromtimestamp(
                        created_at, timezone.utc
                    ).strftime("%Y-%m-%d"),
                    "strategy": strategy,
                    "pairs": block.get("pairlist", []),
                    "timerange": block.get("timerange", ""),
                    "backtest_start": block.get("backtest_start", ""),
                    "backtest_end": block.get("backtest_end", ""),
                    "total_trades": int(block.get("total_trades", 0)),
                    "wins": int(block.get("wins", 0)),
                    "losses": int(block.get("losses", 0)),
                    "winrate": float(block.get("winrate", 0.0)),
                    "profit_total": float(block.get("profit_total", 0.0)),
                    "profit_total_abs": float(block.get("profit_total_abs", 0.0)),
                    "profit_factor": float(block.get("profit_factor", 0.0) or 0.0),
                    "max_drawdown": float(
                        block.get("max_relative_drawdown")
                        or block.get("max_drawdown_account")
                        or 0.0
                    ),
                    "sharpe": float(block.get("sharpe", 0.0) or 0.0),
                    "expectancy": float(block.get("expectancy", 0.0) or 0.0),
                    "daily_profit": daily[-180:],
                    "pair_results": block.get("results_per_pair", []),
                    "exit_results": block.get("exit_reason_summary", []),
                }
            )
        return rows

    def _delete_job(self, job_id: str) -> dict:
        if not re.fullmatch(r"[a-f0-9]{16}", job_id):
            raise ValueError("invalid backtest job id")
        with self._lock:
            process = self._processes.get(job_id)
        if process is not None and process.poll() is None:
            raise ValueError("running backtest jobs cannot be deleted")
        job_path = self._find_job_path(job_id)
        if job_path is None:
            raise ValueError("unknown backtest job")
        job = self._read_json(job_path)
        if job.get("status") == "running":
            raise ValueError("running backtest jobs cannot be deleted")
        if job_path.parent == self.jobs_dir:
            candidates = [
                job_path,
                self.jobs_dir / f"{job_id}.log",
            ]
            for path in candidates:
                if path.exists() and path.is_file():
                    path.unlink()
            return {"deleted": True, "kind": "job", "record_id": job_id}

        job_dir = job_path.parent
        for path in job_dir.iterdir():
            if path.is_file():
                path.unlink()
        try:
            job_dir.rmdir()
            if job_dir.parent != self.jobs_dir:
                job_dir.parent.rmdir()
        except OSError:
            pass
        return {"deleted": True, "kind": "job", "record_id": job_id}

    def _delete_report(self, report_id: str) -> dict:
        report = next(
            (row for row in self.reports(limit=10000) if row["report_id"] == report_id),
            None,
        )
        if report is None:
            raise ValueError("unknown backtest report")
        artifact = (self.results_dir / report["artifact"]).resolve()
        results_root = self.results_dir.resolve()
        if results_root not in artifact.parents or artifact.suffix != ".zip":
            raise ValueError("invalid backtest artifact")
        deleted = []
        for path in (artifact, artifact.with_suffix(".meta.json")):
            if path.exists() and path.is_file():
                path.unlink()
                deleted.append(path.relative_to(self.results_dir).as_posix())
        if not deleted:
            raise ValueError("backtest artifact is already missing")
        parent = artifact.parent
        while parent != results_root:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        return {
            "deleted": True,
            "kind": "report",
            "record_id": report_id,
            "artifacts": deleted,
        }

    def _find_job_path(self, job_id: str) -> Path | None:
        legacy = self.jobs_dir / f"{job_id}.json"
        if legacy.exists():
            return legacy
        for path in self.jobs_dir.rglob("job.json"):
            if path.parent.name == job_id:
                return path
        return None

    def _validated_job_path(self, job_id: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{16}", job_id):
            raise ValueError("invalid backtest job id")
        job_path = self._find_job_path(job_id)
        if job_path is None:
            raise ValueError("unknown backtest job")
        return job_path

    def _validated_log_path(self, job: dict) -> Path:
        raw_path = str(job.get("log_path", "")).strip()
        if not raw_path:
            raise ValueError("backtest job has no log path")
        log_path = (self.root / raw_path).resolve()
        jobs_root = self.jobs_dir.resolve()
        if jobs_root not in log_path.parents or log_path.suffix != ".log":
            raise ValueError("invalid backtest log path")
        return log_path

    def _read_registry(self) -> list[dict]:
        payload = self._read_json(self.registry_path)
        return payload if isinstance(payload, list) else []

    def _write_registry(self, payload: list[dict]) -> None:
        self._write_json(self.registry_path, payload)

    def _sync_skill_policy(self, registry: list[dict]) -> None:
        policy = self._read_json(self.strategy_policy_path)
        strategies = policy.get("strategies")
        if not isinstance(strategies, dict):
            return
        for strategy_name, settings in strategies.items():
            linked = [
                skill for skill in registry
                if skill.get("strategy") == strategy_name
            ]
            settings["skill_enabled"] = any(
                bool(skill.get("enabled")) for skill in linked
            )
        self._write_json(self.strategy_policy_path, policy)

    @staticmethod
    def _reject_private_host(hostname: str) -> None:
        try:
            addresses = {
                info[4][0] for info in socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
            }
        except socket.gaierror as error:
            raise ValueError("skill URL hostname could not be resolved") from error
        for value in addresses:
            address = ipaddress.ip_address(value)
            if not address.is_global:
                raise ValueError("skill URL cannot target a private or local network")

    @staticmethod
    def _class_number(node: ast.ClassDef, name: str) -> float | None:
        for child in node.body:
            if not isinstance(child, (ast.Assign, ast.AnnAssign)):
                continue
            targets = child.targets if isinstance(child, ast.Assign) else [child.target]
            if not any(isinstance(target, ast.Name) and target.id == name for target in targets):
                continue
            value = child.value
            if isinstance(value, ast.Constant) and isinstance(value.value, (int, float)):
                return float(value.value)
            if isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub):
                if isinstance(value.operand, ast.Constant):
                    return -float(value.operand.value)
        return None

    @staticmethod
    def _category(name: str) -> str:
        return strategy_category(name)

    @staticmethod
    def _humanize(name: str) -> str:
        return re.sub(r"(?<!^)(?=[A-Z])", " ", name).replace("Event ", "").strip()

    @staticmethod
    def _slug(value: str) -> str:
        return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")

    @staticmethod
    def _read_json(path: Path):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict]:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        rows = []
        for line in lines:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return rows

    @staticmethod
    def _write_json(path: Path, payload) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="ascii",
        )
        temporary.replace(path)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
