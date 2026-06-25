#!/usr/bin/env python
"""Daily coin analysis: rank focus + mover + catalyst coins by technical setup,
momentum, and sentiment; write the report and push a Telegram digest of the top
setups. Runs once a day on a timer."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from control_plane.lab_service import TradingLab   # noqa: E402
from control_plane.service import ControlPlane      # noqa: E402


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    lab = TradingLab(root, control_plane=ControlPlane(root))
    report = lab._daily_analysis()
    top = report.get("ranked", [])[:6]
    print("daily-analysis: top setups")
    for r in top:
        print(f"  {r['pair']:<12} ${r['price']:<10} score={r['score']:<5} {', '.join(r['notes'][:3])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
