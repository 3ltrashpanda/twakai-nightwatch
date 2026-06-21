from __future__ import annotations

from pathlib import Path

from event_pipeline.providers.base import IngestionProvider
from event_pipeline.providers.feather_ohlcv import FeatherOHLCVProvider
from event_pipeline.providers.twak_mcp import TwakMcpProvider


def build_provider(
    name: str,
    *,
    data_dir: Path | None = None,
    max_rows: int | None = None,
) -> IngestionProvider:
    if name == FeatherOHLCVProvider.provider_name:
        if data_dir is None:
            raise ValueError("data_dir is required for feather_ohlcv provider")
        return FeatherOHLCVProvider(data_dir=data_dir, max_rows=max_rows)
    if name == TwakMcpProvider.provider_name:
        return TwakMcpProvider()
    raise ValueError(f"unknown provider: {name}")
