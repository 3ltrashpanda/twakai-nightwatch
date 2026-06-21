#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import json
import sqlite3
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from event_pipeline.catalog import STRATEGY_EVENT_MAP
from event_pipeline.strategy_taxonomy import (
    RECOMMENDED_MISSING_STRATEGIES,
    STRATEGY_CATEGORIES,
    strategy_profile,
)


@dataclass
class StrategyAudit:
    name: str
    file: str
    category: str
    category_label: str
    family: str
    status: str
    indicator_families: list[str]
    event_names: list[str]
    has_controls: bool
    timeframe: str | None
    stoploss: float | None
    issues: list[str]


PARAMETER_TYPES = {
    "IntParameter",
    "DecimalParameter",
    "RealParameter",
    "BooleanParameter",
    "CategoricalParameter",
}
CONTROL_NAMES = {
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


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Audit strategy taxonomy, event coverage, and local database readiness."
    )
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--json", type=Path, default=Path("reports/strategy_inventory.json"))
    parser.add_argument("--markdown", type=Path, default=Path("reports/strategy_inventory.md"))
    args = parser.parse_args()

    root = args.root.resolve()
    strategies = audit_strategies(root / "user_data" / "strategies")
    databases = audit_databases(root / "user_data")
    payload = {
        "schema_version": 1,
        "strategies": [asdict(row) for row in strategies],
        "database_readiness": databases,
        "recommended_missing_strategies": list(RECOMMENDED_MISSING_STRATEGIES),
    }

    json_path = resolve_output(root, args.json)
    markdown_path = resolve_output(root, args.markdown)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    markdown_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    markdown_path.write_text(render_markdown(payload), encoding="utf-8")
    print(f"wrote {json_path}")
    print(f"wrote {markdown_path}")
    return 0


def audit_strategies(strategy_dir: Path) -> list[StrategyAudit]:
    rows: list[StrategyAudit] = []
    for path in sorted(strategy_dir.glob("*.py")):
        if path.name.startswith("_") or path.name == "event_strategy_base.py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError) as error:
            rows.append(
                StrategyAudit(
                    name=path.stem,
                    file=path.name,
                    category="legacy_experimental",
                    category_label=STRATEGY_CATEGORIES["legacy_experimental"].label,
                    family="parse_error",
                    status="error",
                    indicator_families=[],
                    event_names=[],
                    has_controls=False,
                    timeframe=None,
                    stoploss=None,
                    issues=[f"parse_error:{error.__class__.__name__}"],
                )
            )
            continue
        for node in tree.body:
            if not isinstance(node, ast.ClassDef) or not class_uses_strategy(node):
                continue
            profile = strategy_profile(node.name)
            events = sorted(STRATEGY_EVENT_MAP.get(node.name, ()))
            controls = class_controls(node)
            issues = []
            if profile.status != "active":
                issues.append(profile.status)
            if (
                node.name not in STRATEGY_EVENT_MAP
                and profile.category not in {"legacy_experimental", "router_composite"}
            ):
                issues.append("missing_event_catalog")
            if node.name in STRATEGY_EVENT_MAP and not events:
                issues.append("empty_event_catalog")
            if not controls and profile.category not in {"legacy_experimental", "router_composite"}:
                issues.append("no_tunable_controls")
            rows.append(
                StrategyAudit(
                    name=node.name,
                    file=path.name,
                    category=profile.category,
                    category_label=STRATEGY_CATEGORIES[profile.category].label,
                    family=profile.family,
                    status=profile.status,
                    indicator_families=list(profile.indicator_families),
                    event_names=events,
                    has_controls=bool(controls),
                    timeframe=class_literal(node, "timeframe"),
                    stoploss=class_number(node, "stoploss"),
                    issues=issues,
                )
            )
    return sorted(rows, key=lambda row: (row.category, row.name))


def audit_databases(user_data: Path) -> list[dict]:
    database_paths = sorted(user_data.rglob("*.sqlite")) + sorted(user_data.rglob("*.db"))
    rows = []
    for path in database_paths:
        try:
            with sqlite3.connect(path) as connection:
                table_names = [
                    row[0]
                    for row in connection.execute(
                        "select name from sqlite_master where type='table' order by name"
                    )
                ]
                tables = {
                    table: [
                        column[1]
                        for column in connection.execute(f"pragma table_info({quote_identifier(table)})")
                    ]
                    for table in table_names
                }
        except sqlite3.Error as error:
            rows.append(
                {
                    "path": str(path.relative_to(user_data.parent)),
                    "status": "error",
                    "error": str(error),
                    "tables": {},
                }
            )
            continue
        readiness = classify_database(path, tables)
        rows.append(
            {
                "path": str(path.relative_to(user_data.parent)),
                "status": readiness,
                "tables": tables,
            }
        )
    return rows


def classify_database(path: Path, tables: dict[str, list[str]]) -> str:
    table_set = set(tables)
    if {"paper_events", "paper_positions"} <= table_set:
        return "paper_trading_ready"
    if {"live_fingerprint_lookup", "strategy_reaction_rankings", "indicator_reaction_rankings"} <= table_set:
        return "live_fingerprint_cache_ready"
    if {"confirmation_observations", "confirmation_snapshots"} <= table_set:
        return "confirmation_history_ready"
    if {"signal_snapshots"} <= table_set:
        return "signal_snapshot_history_ready"
    if {"event_occurrences", "strategy_fingerprints"} <= table_set:
        return "research_snapshot_ready"
    if "trades" in path.name:
        return "freqtrade_runtime"
    return "unclassified"


def class_uses_strategy(node: ast.ClassDef) -> bool:
    for base in node.bases:
        if isinstance(base, ast.Name) and base.id == "IStrategy":
            return True
        if isinstance(base, ast.Attribute) and base.attr == "IStrategy":
            return True
    return False


def class_controls(node: ast.ClassDef) -> list[str]:
    controls = []
    for child in node.body:
        if not isinstance(child, (ast.Assign, ast.AnnAssign)):
            continue
        targets = child.targets if isinstance(child, ast.Assign) else [child.target]
        if not any(isinstance(target, ast.Name) for target in targets):
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id in CONTROL_NAMES:
                controls.append(target.id)
        value = child.value
        if isinstance(value, ast.Call):
            function = value.func
            name = function.id if isinstance(function, ast.Name) else getattr(function, "attr", "")
            if name in PARAMETER_TYPES:
                controls.extend(target.id for target in targets if isinstance(target, ast.Name))
    return controls


def class_literal(node: ast.ClassDef, attribute: str) -> str | None:
    for child in node.body:
        if not isinstance(child, (ast.Assign, ast.AnnAssign)):
            continue
        targets = child.targets if isinstance(child, ast.Assign) else [child.target]
        if not any(isinstance(target, ast.Name) and target.id == attribute for target in targets):
            continue
        if isinstance(child.value, ast.Constant) and isinstance(child.value.value, str):
            return child.value.value
    return None


def class_number(node: ast.ClassDef, attribute: str) -> float | None:
    for child in node.body:
        if not isinstance(child, (ast.Assign, ast.AnnAssign)):
            continue
        targets = child.targets if isinstance(child, ast.Assign) else [child.target]
        if not any(isinstance(target, ast.Name) and target.id == attribute for target in targets):
            continue
        if isinstance(child.value, ast.Constant) and isinstance(child.value.value, (int, float)):
            return float(child.value.value)
        if isinstance(child.value, ast.UnaryOp) and isinstance(child.value.op, ast.USub):
            if isinstance(child.value.operand, ast.Constant):
                return -float(child.value.operand.value)
    return None


def quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def resolve_output(root: Path, output: Path) -> Path:
    return output if output.is_absolute() else root / output


def render_markdown(payload: dict) -> str:
    lines = [
        "# Strategy Inventory and Database Readiness",
        "",
        "This report is generated by `scripts/audit_strategy_inventory.py`.",
        "",
        "## Strategy Categories",
        "",
    ]
    for category in STRATEGY_CATEGORIES.values():
        lines.append(f"- `{category.id}`: {category.label} — {category.description}")
    lines.extend(["", "## Strategies", ""])
    lines.append("| Strategy | Category | Family | Status | Events | Issues |")
    lines.append("| --- | --- | --- | --- | ---: | --- |")
    for row in payload["strategies"]:
        issues = ", ".join(row["issues"]) if row["issues"] else "none"
        lines.append(
            f"| `{row['name']}` | {row['category_label']} | `{row['family']}` | "
            f"`{row['status']}` | {len(row['event_names'])} | {issues} |"
        )
    lines.extend(["", "## Database Readiness", ""])
    lines.append("| Database | Status | Tables |")
    lines.append("| --- | --- | ---: |")
    for row in payload["database_readiness"]:
        lines.append(f"| `{row['path']}` | `{row['status']}` | {len(row['tables'])} |")
    lines.extend(["", "## Recommended Missing Strategies", ""])
    for row in payload["recommended_missing_strategies"]:
        lines.append(f"- `{row['name']}` (`{row['category']}`): {row['reason']}")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
