#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from control_plane.service import ControlPlane


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a TWAK-signed agent heartbeat.")
    parser.add_argument("--unsigned", action="store_true")
    args = parser.parse_args()
    proof = ControlPlane(REPO_ROOT).create_heartbeat(sign=not args.unsigned)
    print(json.dumps(proof.to_dict(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
