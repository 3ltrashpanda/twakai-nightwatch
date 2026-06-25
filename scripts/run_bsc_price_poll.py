#!/usr/bin/env python
"""Poll CoinGecko for BSC-only competition tokens (not on the Binance US WS feed,
e.g. PENDLE, TON) and upsert live 5m candles, building a real feed over time plus a
fresh mark. Runs on a short timer. Best-effort: prints the count and exits."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from control_plane.lab_service import TradingLab  # noqa: E402
from control_plane.service import ControlPlane     # noqa: E402


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    lab = TradingLab(root, control_plane=ControlPlane(root))
    n = lab._poll_bsc_prices()
    sigs = lab._generate_magnet_signals()
    print(f"bsc-poll: upserted {n} candle(s), generated {sigs} magnet signal(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
