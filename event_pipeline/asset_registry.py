from __future__ import annotations

from dataclasses import dataclass
import time

from event_pipeline.confirmation_sources.base import JsonHttpClient
from event_pipeline.confirmation_sources.trust_wallet import TrustWalletSource


BSC_COIN_ID = 20000714
BSC_NATIVE_CONTRACT = "0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE"


@dataclass
class RegistryClients:
    cmc_api_key: str
    trust_wallet_access_id: str
    trust_wallet_hmac_secret: str
    cmc_base_url: str = "https://pro-api.coinmarketcap.com"
    client: JsonHttpClient | None = None

    def __post_init__(self) -> None:
        client = self.client or JsonHttpClient()
        self.client = client
        self.trust_wallet = TrustWalletSource(
            access_id=self.trust_wallet_access_id,
            hmac_secret=self.trust_wallet_hmac_secret,
            asset_ids={},
            client=client,
            min_request_interval=0.0,
        )

    def cmc_map(self, symbols: list[str]) -> dict[str, list[dict]]:
        results: dict[str, list[dict]] = {symbol: [] for symbol in symbols}
        for start in range(0, len(symbols), 20):
            batch = symbols[start:start + 20]
            try:
                payload = self._cmc_map_request(batch)
            except Exception:
                payload = {"data": []}
                for symbol in batch:
                    try:
                        single = self._cmc_map_request([symbol])
                    except Exception:
                        continue
                    payload["data"].extend(single.get("data", []))
            for row in payload.get("data", []):
                symbol = str(row.get("symbol", "")).upper()
                if symbol in results:
                    results[symbol].append(row)
        return results

    def _cmc_map_request(self, symbols: list[str]) -> dict:
        return self.client.request_json(
            "GET",
            f"{self.cmc_base_url.rstrip('/')}/v1/cryptocurrency/map",
            params={"symbol": ",".join(symbols), "limit": 5000, "sort": "cmc_rank"},
            headers={"X-CMC_PRO_API_KEY": self.cmc_api_key},
        )

    def trust_wallet_bsc_search(self, symbol: str) -> list[dict]:
        payload = self.trust_wallet._get(
            "/v1/search/assets",
            {"query": symbol, "networks": str(BSC_COIN_ID), "limit": 20},
        )
        docs = list(payload.get("docs", []))
        if symbol == "BNB":
            native_payload = self.trust_wallet._get(
                "/v1/search/assets",
                {"query": symbol, "networks": "714", "limit": 20},
            )
            docs.extend(native_payload.get("docs", []))
        return [
            row
            for row in docs
            if str(row.get("symbol", "")).upper() == symbol
        ]


def build_registry(
    symbols: list[str],
    *,
    cmc_rows: dict[str, list[dict]] | None = None,
    trust_wallet_rows: dict[str, list[dict]] | None = None,
    configured_asset_ids: dict[str, str] | None = None,
    configured_contracts: dict[str, str] | None = None,
    generated_at: int | None = None,
) -> dict:
    cmc_rows = cmc_rows or {}
    trust_wallet_rows = trust_wallet_rows or {}
    configured_asset_ids = configured_asset_ids or {}
    configured_contracts = configured_contracts or {}
    generated_at = int(generated_at or time.time())
    assets = []
    for symbol in sorted(set(symbols)):
        cmc_matches = [
            row for row in cmc_rows.get(symbol, [])
            if int(row.get("is_active", 1) or 0) == 1
        ]
        cmc = cmc_matches[0] if len(cmc_matches) == 1 else None
        tw_matches = _verified_trust_wallet_matches(
            trust_wallet_rows.get(symbol, []),
            symbol=symbol,
        )
        tw = tw_matches[0] if len(tw_matches) == 1 else None
        asset_id = str(tw.get("asset_id", "")) if tw else str(
            configured_asset_ids.get(symbol, "")
        )
        contract = _contract_from_asset_id(asset_id)
        if symbol == "BNB" and asset_id == "c714":
            contract = BSC_NATIVE_CONTRACT
        contract = contract or str(configured_contracts.get(symbol, ""))
        identity_status = _identity_status(cmc_matches, tw_matches, asset_id, contract)
        pool_status = "unresolved"
        execution_eligible = identity_status == "verified" and pool_status == "verified"
        assets.append(
            {
                "symbol": symbol,
                "pair": f"{symbol}/USDT",
                "cmc_id": int(cmc["id"]) if cmc else None,
                "cmc_name": str(cmc.get("name", "")) if cmc else "",
                "cmc_slug": str(cmc.get("slug", "")) if cmc else "",
                "cmc_status": (
                    "verified" if cmc
                    else "ambiguous" if len(cmc_matches) > 1
                    else "unresolved"
                ),
                "cmc_match_count": len(cmc_matches),
                "trust_wallet_asset_id": asset_id,
                "trust_wallet_verified": bool(tw),
                "trust_wallet_match_count": len(tw_matches),
                "bsc_contract": contract,
                "bsc_identity_status": identity_status,
                "pancakeswap_pool": "",
                "pool_status": pool_status,
                "execution_eligible": execution_eligible,
                "block_reasons": _block_reasons(
                    cmc,
                    cmc_matches,
                    tw,
                    tw_matches,
                    asset_id,
                    contract,
                ),
                "provenance": {
                    "cmc": "coinmarketcap_map" if cmc_matches else "missing",
                    "trust_wallet": (
                        "trust_wallet_search"
                        if tw_matches else
                        "configured" if asset_id else "missing"
                    ),
                    "bsc_contract": (
                        "trust_wallet_asset_id"
                        if tw and contract else
                        "configured" if contract else "missing"
                    ),
                },
                "generated_at": generated_at,
            }
        )
    counts = {
        "total": len(assets),
        "cmc_verified": sum(row["cmc_status"] == "verified" for row in assets),
        "trust_wallet_verified": sum(row["trust_wallet_verified"] for row in assets),
        "bsc_verified": sum(row["bsc_identity_status"] == "verified" for row in assets),
        "provisional": sum(row["bsc_identity_status"] == "provisional" for row in assets),
        "ambiguous": sum(
            row["cmc_status"] == "ambiguous"
            or row["bsc_identity_status"] == "ambiguous"
            for row in assets
        ),
        "pool_verified": sum(row["pool_status"] == "verified" for row in assets),
        "execution_eligible": sum(row["execution_eligible"] for row in assets),
    }
    return {
        "schema_version": 1,
        "generated_at": generated_at,
        "chain": "bsc",
        "counts": counts,
        "assets": assets,
    }


def _verified_trust_wallet_matches(rows: list[dict], *, symbol: str = "") -> list[dict]:
    matches = []
    for row in rows:
        asset_id = str(row.get("asset_id", ""))
        verified = bool(row.get("verified")) or "trustwallet" in {
            str(value).lower() for value in row.get("verifiers", [])
        }
        is_bsc_token = asset_id.startswith(f"c{BSC_COIN_ID}_t")
        is_native_bnb = symbol == "BNB" and asset_id == "c714"
        if verified and (is_bsc_token or is_native_bnb):
            matches.append(row)
    unique = {str(row.get("asset_id")): row for row in matches}
    return list(unique.values())


def _contract_from_asset_id(asset_id: str) -> str:
    marker = "_t"
    return asset_id.split(marker, 1)[1] if marker in asset_id else ""


def _identity_status(
    cmc_matches: list[dict],
    tw_matches: list[dict],
    asset_id: str,
    contract: str,
) -> str:
    if len(cmc_matches) > 1 or len(tw_matches) > 1:
        return "ambiguous"
    if len(cmc_matches) == 1 and len(tw_matches) == 1 and asset_id and contract:
        return "verified"
    if asset_id or contract:
        return "provisional"
    return "unresolved"


def _block_reasons(
    cmc: dict | None,
    cmc_matches: list[dict],
    tw: dict | None,
    tw_matches: list[dict],
    asset_id: str,
    contract: str,
) -> list[str]:
    reasons = []
    if len(cmc_matches) > 1:
        reasons.append("cmc_symbol_ambiguous")
    elif cmc is None:
        reasons.append("cmc_id_unresolved")
    if len(tw_matches) > 1:
        reasons.append("trust_wallet_bsc_ambiguous")
    elif tw is None:
        reasons.append(
            "trust_wallet_unverified" if asset_id else "trust_wallet_asset_unresolved"
        )
    if not contract:
        reasons.append("bsc_contract_unresolved")
    reasons.append("pancakeswap_pool_unresolved")
    return reasons
