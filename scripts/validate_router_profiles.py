#!/usr/bin/env python3
from __future__ import annotations

import argparse
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.router_profiles import active_profile, load_router_profiles


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate router profile configuration.")
    parser.add_argument("profile_file", nargs="?", default="user_data/signals/router_profiles.json")
    parser.add_argument("--profile")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    payload = load_router_profiles(Path(args.profile_file))
    profile = active_profile(payload, args.profile)
    print(
        "router_profile_valid=1 "
        f"active_profile={profile['profile_name']} "
        f"default_mode={payload['execution_boundary']['default_mode']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
