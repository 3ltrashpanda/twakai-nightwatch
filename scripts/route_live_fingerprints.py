#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.pipeline import EventResearchPipeline


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Route latest candles using persisted research fingerprints."
    )
    parser.add_argument("--data-dir", default="user_data/data/binanceus")
    parser.add_argument("--fingerprint-dir", default="user_data/signals/router")
    parser.add_argument("--output-dir", default="user_data/signals/router")
    parser.add_argument("--timeframe", default="5m")
    parser.add_argument("--live-candle-limit", type=int, default=5000)
    parser.add_argument("--market-data-max-age", type=int, default=1800)
    parser.add_argument("--pair", action="append", dest="pairs")
    parser.add_argument("--confirmation-file")
    parser.add_argument("--strategy-policy-file")
    parser.add_argument("--skill-flow-file", default="user_data/agent/skill_flow_policy.json")
    parser.add_argument("--skill-registry-file", default="user_data/agent/trading_skills.json")
    parser.add_argument("--router-profiles-file", default="user_data/signals/router_profiles.json")
    parser.add_argument(
        "--router-policy-proposals-file",
        default="user_data/agent/router_policy_proposals.json",
    )
    parser.add_argument("--control-state-file", default="user_data/agent/control_state.json")
    parser.add_argument("--intent-config", default="user_data/signals/sources.json")
    parser.add_argument(
        "--competition-config",
        default="user_data/signals/competition.json",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    pipeline = EventResearchPipeline(
        data_dir=Path(args.data_dir),
        database_url=None,
        output_dir=Path(args.output_dir),
        confirmation_file=Path(args.confirmation_file) if args.confirmation_file else None,
        strategy_policy_file=(
            Path(args.strategy_policy_file) if args.strategy_policy_file else None
        ),
        market_frame_rows=args.live_candle_limit,
        trade_intent_config=(
            json.loads(Path(args.intent_config).read_text(encoding="utf-8"))
            if args.intent_config and Path(args.intent_config).exists()
            else {}
        ),
        competition_config_file=(
            Path(args.competition_config) if args.competition_config else None
        ),
        market_data_max_age_seconds=args.market_data_max_age,
        skill_flow_file=Path(args.skill_flow_file) if args.skill_flow_file else None,
        skill_registry_file=(
            Path(args.skill_registry_file) if args.skill_registry_file else None
        ),
        router_profiles_file=(
            Path(args.router_profiles_file) if args.router_profiles_file else None
        ),
        router_policy_proposals_file=(
            Path(args.router_policy_proposals_file)
            if args.router_policy_proposals_file
            else None
        ),
        control_state_file=(
            Path(args.control_state_file) if args.control_state_file else None
        ),
    )
    outputs = pipeline.route_latest(
        fingerprint_dir=Path(args.fingerprint_dir),
        timeframe=args.timeframe,
        pairs=set(args.pairs) if args.pairs else None,
    )
    for name, path in outputs.items():
        print(f"{name}: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
