#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
import urllib.parse
import urllib.request
import urllib.error

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from control_plane.token_worker import (
    BSC_REGISTRY,
    KLINE_ENDPOINTS,
    NATIVE_COMPETITION_SYMBOLS,
    _klines_to_df,
)
from event_pipeline.market_structure.schema import ensure_schema, open_db, transaction


DEFAULT_TIMEFRAMES = ("5m", "15m", "1h")
DEFAULT_LIMIT = 1000
GECKOTERMINAL_BASE_URL = "https://api.geckoterminal.com/api/v2"
GECKOTERMINAL_TIMEFRAMES = {
    "5m": ("minute", 5),
    "15m": ("minute", 15),
    "1h": ("hour", 1),
}


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def competition_symbols(root: Path) -> set[str]:
    cfg = _read_json(root / "user_data/signals/competition.json")
    symbols = {
        str(value).upper()
        for value in cfg.get("eligible_symbols", [])
        if str(value).strip()
    }
    return symbols | NATIVE_COMPETITION_SYMBOLS


def executable_symbols(root: Path) -> set[str]:
    symbols = competition_symbols(root)
    registry_symbols = set(BSC_REGISTRY) | NATIVE_COMPETITION_SYMBOLS
    registry_path = root / "user_data/signals/asset_registry.json"
    registry = _read_json(registry_path)
    for asset in registry.get("assets", []):
        symbol = str(asset.get("symbol", "")).upper()
        contract = str(asset.get("bsc_contract", "")).strip()
        if symbol and contract:
            registry_symbols.add(symbol)
    return {symbol for symbol in symbols & registry_symbols if symbol != "USDT"}


def contract_map(root: Path) -> dict[str, str]:
    contracts = dict(BSC_REGISTRY)
    for symbol in NATIVE_COMPETITION_SYMBOLS:
        contracts.setdefault(symbol, "BNB")
    registry = _read_json(root / "user_data/signals/asset_registry.json")
    for asset in registry.get("assets", []):
        symbol = str(asset.get("symbol", "")).upper()
        contract = str(asset.get("bsc_contract", "")).strip()
        if symbol and contract:
            contracts[symbol] = contract
    return contracts


def _request_json(url: str, *, retries: int = 2, retry_delay: float = 4.0) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "TwakAI/1.0"})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < retries:
                time.sleep(retry_delay * (attempt + 1))
                continue
            raise


def fetch_klines(symbol: str, timeframe: str, limit: int) -> tuple[list, str, str | None]:
    query = urllib.parse.urlencode(
        {"symbol": f"{symbol}USDT", "interval": timeframe, "limit": limit}
    )
    last_error: str | None = None
    for endpoint in KLINE_ENDPOINTS:
        url = f"{endpoint}?{query}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "TwakAI/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read()), endpoint, None
        except Exception as exc:
            last_error = str(exc)
    return [], "", last_error


def discover_geckoterminal_pool(contract: str) -> tuple[str, str, str | None]:
    if not contract or contract == "BNB":
        return "", "base", "native BNB has no BEP-20 token pool lookup"
    token = contract.lower()
    url = f"{GECKOTERMINAL_BASE_URL}/networks/bsc/tokens/{token}/pools"
    try:
        payload = _request_json(url)
    except Exception as exc:
        return "", "base", str(exc)

    candidates = []
    for row in payload.get("data", []) if isinstance(payload, dict) else []:
        attrs = row.get("attributes", {})
        rel = row.get("relationships", {})
        base_id = (
            rel.get("base_token", {})
            .get("data", {})
            .get("id", "")
            .lower()
        )
        quote_id = (
            rel.get("quote_token", {})
            .get("data", {})
            .get("id", "")
            .lower()
        )
        token_side = "base" if base_id.endswith(token) else "quote" if quote_id.endswith(token) else "base"
        reserve = float(attrs.get("reserve_in_usd") or 0.0)
        address = str(attrs.get("address") or "").lower()
        if address:
            candidates.append((reserve, address, token_side))
    if not candidates:
        return "", "base", "no bsc pools returned"
    candidates.sort(reverse=True)
    _, address, token_side = candidates[0]
    return address, token_side, None


def fetch_geckoterminal_ohlcv(
    contract: str,
    timeframe: str,
    limit: int,
) -> tuple[list, str, str | None]:
    mapped = GECKOTERMINAL_TIMEFRAMES.get(timeframe)
    if mapped is None:
        return [], "", f"unsupported geckoterminal timeframe {timeframe}"
    pool, token_side, error = discover_geckoterminal_pool(contract)
    if not pool:
        return [], "", error
    gt_timeframe, aggregate = mapped
    query = urllib.parse.urlencode(
        {
            "aggregate": aggregate,
            "limit": min(max(1, limit), 1000),
            "currency": "usd",
            "token": token_side,
        }
    )
    url = (
        f"{GECKOTERMINAL_BASE_URL}/networks/bsc/pools/{pool}"
        f"/ohlcv/{gt_timeframe}?{query}"
    )
    try:
        payload = _request_json(url)
    except Exception as exc:
        return [], pool, str(exc)
    raw = (
        payload.get("data", {})
        .get("attributes", {})
        .get("ohlcv_list", [])
        if isinstance(payload, dict)
        else []
    )
    rows = [
        [
            int(item[0]) * 1000,
            float(item[1]),
            float(item[2]),
            float(item[3]),
            float(item[4]),
            float(item[5] if len(item) > 5 else 0.0),
        ]
        for item in raw
        if len(item) >= 5
    ]
    return rows, pool, None


def store_candles(conn, pair: str, timeframe: str, rows, source: str) -> int:
    df = _klines_to_df(rows)
    if df.empty:
        return 0
    inserted = 0
    with transaction(conn):
        for ts, row in df.iterrows():
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO candles
                  (pair, timeframe, ts, open, high, low, close, volume, source)
                VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    pair,
                    timeframe,
                    int(ts),
                    float(row["open"]),
                    float(row["high"]),
                    float(row["low"]),
                    float(row["close"]),
                    float(row["volume"]),
                    source,
                ),
            )
            inserted += int(cur.rowcount or 0)
    return inserted


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backfill competition OHLCV candles into market_structure.sqlite."
    )
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("user_data/agent/market_structure.sqlite"),
    )
    parser.add_argument(
        "--symbols",
        default="",
        help="Comma-separated symbols. Default: executable competition registry.",
    )
    parser.add_argument(
        "--timeframes",
        default=",".join(DEFAULT_TIMEFRAMES),
        help="Comma-separated timeframes.",
    )
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    parser.add_argument("--delay", type=float, default=0.15)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    root = args.root.resolve()
    symbols = (
        {value.strip().upper() for value in args.symbols.split(",") if value.strip()}
        if args.symbols.strip()
        else executable_symbols(root)
    )
    contracts = contract_map(root)
    timeframes = [value.strip() for value in args.timeframes.split(",") if value.strip()]
    db_path = args.db if args.db.is_absolute() else root / args.db
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = open_db(db_path)
    ensure_schema(conn)

    results = []
    total_inserted = 0
    for symbol in sorted(symbols):
        pair = f"{symbol}/USDT"
        for timeframe in timeframes:
            rows, endpoint, error = fetch_klines(symbol, timeframe, max(1, args.limit))
            source = "binanceus_rest" if ".us" in endpoint else "binance_rest" if endpoint else ""
            pool = ""
            if not rows:
                gt_rows, pool, gt_error = fetch_geckoterminal_ohlcv(
                    contracts.get(symbol, ""),
                    timeframe,
                    max(1, args.limit),
                )
                if gt_rows:
                    rows = gt_rows
                    source = "geckoterminal_bsc"
                    endpoint = f"geckoterminal:{pool}"
                    error = None
                elif gt_error:
                    error = f"{error}; geckoterminal={gt_error}" if error else gt_error
            inserted = 0
            if rows:
                inserted = store_candles(
                    conn,
                    pair,
                    timeframe,
                    rows,
                    source,
                )
                total_inserted += inserted
            results.append(
                {
                    "symbol": symbol,
                    "pair": pair,
                    "timeframe": timeframe,
                    "rows": len(rows),
                    "inserted": inserted,
                    "source": endpoint.rsplit("/", 2)[0] if endpoint else "",
                    "pool": pool,
                    "error": error,
                }
            )
            status = "OK" if rows else "MISS"
            print(
                f"{status:4} {pair:14} {timeframe:>3} rows={len(rows):4} inserted={inserted:4}"
                + (f" error={error}" if error and not rows else ""),
                flush=True,
            )
            time.sleep(max(0.0, args.delay))

    conn.close()
    out_path = root / "user_data/signals/competition_candle_backfill.json"
    out_path.write_text(
        json.dumps(
            {
                "generated_at": int(time.time()),
                "symbol_count": len(symbols),
                "timeframes": timeframes,
                "total_inserted": total_inserted,
                "results": results,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="ascii",
    )
    print(
        json.dumps(
            {
                "symbol_count": len(symbols),
                "timeframes": timeframes,
                "total_inserted": total_inserted,
                "report": str(out_path),
            },
            separators=(",", ":"),
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
