#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.asset_registry import RegistryClients, build_registry
from event_pipeline.confirmation_sources.factory import _trust_wallet_credentials


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build the canonical CMC, Trust Wallet, and BSC asset registry."
    )
    parser.add_argument(
        "--competition-config",
        type=Path,
        default=Path("user_data/signals/competition.json"),
    )
    parser.add_argument(
        "--source-config",
        type=Path,
        default=Path("user_data/signals/sources.json"),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("user_data/signals/asset_registry.json"),
    )
    parser.add_argument("--trust-wallet-delay", type=float, default=0.15)
    return parser.parse_args()


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="ascii",
        dir=path.parent,
        prefix=f".{path.name}.",
        delete=False,
    ) as handle:
        temporary = Path(handle.name)
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
    temporary.replace(path)


def main() -> int:
    args = parse_args()
    competition = json.loads(args.competition_config.read_text(encoding="utf-8"))
    source_config = json.loads(args.source_config.read_text(encoding="utf-8"))
    symbols = [str(value).upper() for value in competition["eligible_symbols"]]
    cmc_config = source_config.get("sources", {}).get("coinmarketcap", {})
    trust_config = source_config.get("sources", {}).get("trust_wallet", {})
    cmc_key = os.environ.get("CMC_API_KEY") or cmc_config.get("api_key", "")
    access_id, hmac_secret = _trust_wallet_credentials(trust_config)
    clients = RegistryClients(
        cmc_api_key=str(cmc_key),
        trust_wallet_access_id=access_id,
        trust_wallet_hmac_secret=hmac_secret,
        cmc_base_url=cmc_config.get(
            "base_url", "https://pro-api.coinmarketcap.com"
        ),
    )
    cmc_rows = clients.cmc_map(symbols)
    trust_rows = {}
    failures = []
    for symbol in symbols:
        try:
            trust_rows[symbol] = clients.trust_wallet_bsc_search(symbol)
        except Exception as error:
            trust_rows[symbol] = []
            failures.append(
                {"source": "trust_wallet", "symbol": symbol, "error": str(error)}
            )
        time.sleep(max(0.0, args.trust_wallet_delay))
    registry = build_registry(
        symbols,
        cmc_rows=cmc_rows,
        trust_wallet_rows=trust_rows,
        configured_asset_ids=source_config.get("trust_wallet_asset_ids", {}),
        configured_contracts=source_config.get("bsc_contracts", {}),
    )
    registry["failures"] = failures
    registry["status"] = "ok" if not failures else "degraded"
    write_json(args.output, registry)
    print(json.dumps(
        {"status": registry["status"], **registry["counts"], "failures": len(failures)},
        separators=(",", ":"),
        sort_keys=True,
    ))
    return 0 if registry["counts"]["cmc_verified"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
