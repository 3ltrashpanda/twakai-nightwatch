from __future__ import annotations

import json
import subprocess

import pandas as pd

from event_pipeline.providers.base import IngestionProvider


class TwakMcpProvider(IngestionProvider):
    """
    TWAK provider boundary.

    This provider does not replace OHLCV ingestion. It enriches the pipeline with
    live wallet-facing metadata such as token risk, prices, or trending assets.
    It is implemented as a drop-in provider so the ingestion layer can add more
    providers without changing the workers.
    """

    provider_name = "twak_mcp"

    def load_frames(self, timeframe: str, pair_limit: int | None = None) -> dict[str, pd.DataFrame]:
        return {}

    def fetch_trending(self) -> list[dict]:
        return self._run_json(["twak", "trending", "--json"])

    def fetch_price(self, asset_id: str) -> dict:
        return self._run_json(["twak", "price", asset_id, "--json"])

    def fetch_risk(self, asset_id: str) -> dict:
        return self._run_json(["twak", "risk", asset_id, "--json"])

    def _run_json(self, cmd: list[str]):
        completed = subprocess.run(cmd, check=True, capture_output=True, text=True)
        return json.loads(completed.stdout)
