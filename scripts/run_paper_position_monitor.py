#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from control_plane.lab_service import TradingLab


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Monitor one open paper position with live ticker prices."
    )
    parser.add_argument("--position-id", required=True)
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--state-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--heartbeat-dir", default="user_data/agent/paper_monitors")
    parser.add_argument("--run-once", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    lab = TradingLab(args.state_root)
    heartbeat_dir = args.state_root / args.heartbeat_dir
    heartbeat_dir.mkdir(parents=True, exist_ok=True)
    position = _load_open_position(lab, args.position_id)
    pair = str(position["pair"])
    symbol = pair.replace("/", "")
    stream = symbol.lower() + "@ticker"
    heartbeat_path = heartbeat_dir / f"{args.position_id}.json"

    while True:
        price, provider = _latest_price(symbol, stream)
        marked = lab.mark_paper_position(args.position_id, price)
        heartbeat = {
            "position_id": args.position_id,
            "pair": pair,
            "provider": provider,
            "stream": stream,
            "mark_price": price,
            "unrealized_pnl_usd": marked.get("unrealized_pnl_usd", 0.0),
            "unrealized_pnl_pct": marked.get("unrealized_pnl_pct", 0.0),
            "updated_at": int(time.time()),
            "status": "ok",
        }
        heartbeat_path.write_text(
            json.dumps(heartbeat, indent=2, sort_keys=True) + "\n",
            encoding="ascii",
        )
        print(json.dumps(heartbeat, separators=(",", ":"), sort_keys=True), flush=True)
        if args.run_once:
            return 0
        time.sleep(max(1.0, args.interval))


def _load_open_position(lab: TradingLab, position_id: str) -> dict:
    position = next(
        (
            row for row in lab.paper_state().get("open_positions", [])
            if row.get("position_id") == position_id
        ),
        None,
    )
    if position is None:
        raise SystemExit(f"paper position is not open: {position_id}")
    return position


def _latest_price(symbol: str, stream: str) -> tuple[float, str]:
    websocket_price = _websocket_price(stream)
    if websocket_price is not None:
        return websocket_price, "binanceus_websocket"
    url = f"https://api.binance.us/api/v3/ticker/price?symbol={symbol}"
    try:
        with urlopen(url, timeout=8) as response:
            payload = json.loads(response.read())
        return float(payload["price"]), "binanceus_rest_fallback"
    except (OSError, URLError, KeyError, ValueError, json.JSONDecodeError) as error:
        raise RuntimeError(f"unable to retrieve Binance.US ticker: {error}") from error


def _websocket_price(stream: str) -> float | None:
    try:
        import websocket  # type: ignore
    except ImportError:
        return None
    url = f"wss://stream.binance.us:9443/ws/{stream}"
    try:
        socket = websocket.create_connection(url, timeout=8)
        try:
            payload = json.loads(socket.recv())
        finally:
            socket.close()
        return float(payload.get("c") or payload.get("p"))
    except Exception:
        return None


if __name__ == "__main__":
    raise SystemExit(main())
