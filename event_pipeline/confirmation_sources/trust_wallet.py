from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import time
import uuid

from event_pipeline.confirmation_sources.base import (
    ConfirmationObservation,
    ConfirmationSource,
    JsonHttpClient,
    clamp,
    now_timestamp,
    pair_symbol,
)


class TrustWalletSource(ConfirmationSource):
    source_name = "trust_wallet"
    base_url = "https://tws.trustwallet.com"

    def __init__(
        self,
        access_id: str,
        hmac_secret: str,
        asset_ids: dict[str, str],
        client: JsonHttpClient | None = None,
        min_request_interval: float | None = None,
    ) -> None:
        self.access_id = access_id
        self.hmac_secret = hmac_secret
        self.asset_ids = asset_ids
        self.client = client or JsonHttpClient()
        self.min_request_interval = (
            float(min_request_interval)
            if min_request_interval is not None
            else (0.0 if client is not None else 1.05)
        )
        self._last_request_at = 0.0
        self.collection_failures: list[dict[str, str]] = []

    def collect(self, pairs: list[str]) -> list[ConfirmationObservation]:
        self.collection_failures = []
        trending = self._get(
            "/v1/assets/listings",
            {
                "version": 27,
                "currency": "USD",
                "category_id": "trending",
                "limit": 100,
            },
        )
        ranks = {
            str(row.get("asset", {}).get("symbol", "")).upper(): index
            for index, row in enumerate(trending.get("docs", []))
        }
        observations = []
        for pair in pairs:
            symbol = pair_symbol(pair)
            if symbol in ranks:
                observations.append(
                    ConfirmationObservation(
                        source=self.source_name,
                        pair=pair,
                        timestamp=now_timestamp(),
                        trending_score=clamp(1.0 - ranks[symbol] / 100.0, 0.0, 1.0),
                        relevance_score=1.0,
                        source_quality_score=0.85,
                        event_type="trending",
                        external_id=f"trending:{symbol}",
                    )
                )
            asset_id = self.asset_ids.get(symbol)
            if asset_id:
                try:
                    risk_payload = self._get(
                        f"/v2/coinstatus/{asset_id}",
                        {
                            "version": "8.4",
                            "platform": "android",
                            "include_security_info": "true",
                            "include_solana_security_info": "true",
                        },
                    )
                except Exception as exc:
                    self.collection_failures.append(
                        {"pair": pair, "error": f"token_security {asset_id}: {exc}"}
                    )
                    continue
                risk_level = self._risk_level(risk_payload)
                observations.append(
                    ConfirmationObservation(
                        source=self.source_name,
                        pair=pair,
                        timestamp=now_timestamp(),
                        risk_score=risk_level,
                        relevance_score=1.0,
                        source_quality_score=0.95,
                        event_type="token_security",
                        external_id=f"risk:{asset_id}",
                        metadata={"asset_id": asset_id},
                    )
                )
        return observations

    def _get(self, path: str, params: dict) -> dict:
        elapsed = time.monotonic() - self._last_request_at
        if elapsed < self.min_request_interval:
            time.sleep(self.min_request_interval - elapsed)
        headers = self._sign("GET", path, params)
        try:
            return self.client.request_json(
                "GET",
                f"{self.base_url}{path}",
                params=params,
                headers=headers,
            )
        finally:
            self._last_request_at = time.monotonic()

    def _sign(self, method: str, path: str, params: dict) -> dict[str, str]:
        date = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        nonce = str(uuid.uuid4())
        sorted_query = "&".join(f"{key}={params[key]}" for key in sorted(params))
        plaintext = ";".join([method.upper(), path, sorted_query, self.access_id, nonce, date])
        signature = base64.b64encode(
            hmac.new(
                self.hmac_secret.encode("utf-8"),
                plaintext.encode("utf-8"),
                hashlib.sha256,
            ).digest()
        ).decode("ascii")
        return {
            "X-TW-CREDENTIAL": self.access_id,
            "X-TW-NONCE": nonce,
            "X-TW-DATE": date,
            "Authorization": f"HMAC-SHA256 Signature={signature}",
        }

    @staticmethod
    def _risk_level(payload: dict) -> float:
        info = payload.get("securityInfo") or payload.get("solanaSecurityInfo") or {}
        level = str(info.get("riskLevel", "unknown")).lower()
        score = {"low": 0.0, "medium": 0.45, "high": 0.8, "critical": 1.0}.get(level, 0.25)
        if info.get("isHoneypot"):
            return 1.0
        if info.get("hasFreezeAuthority"):
            score = max(score, 0.65)
        return score
