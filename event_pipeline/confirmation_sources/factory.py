from __future__ import annotations

import json
import os
from pathlib import Path

from event_pipeline.confirmation_sources.binance_us import BinanceUsSource
from event_pipeline.confirmation_sources.bnb_agent_news import BnbAgentNewsSource
from event_pipeline.confirmation_sources.btc_regime import BtcRegimeSource
from event_pipeline.confirmation_sources.coinmarketcal import CoinMarketCalSource
from event_pipeline.confirmation_sources.coinmarketcap import CoinMarketCapSource
from event_pipeline.confirmation_sources.coinpaprika import CoinPaprikaSource
from event_pipeline.confirmation_sources.coingecko import CoinGeckoSource
from event_pipeline.confirmation_sources.gdelt import GdeltSource
from event_pipeline.confirmation_sources.stablecoin_flow import StablecoinFlowSource
from event_pipeline.confirmation_sources.trust_wallet import TrustWalletSource


def _trust_wallet_credentials(config: dict) -> tuple[str, str]:
    access_id = str(
        config.get("access_id")
        or os.environ.get("TRUST_WALLET_ACCESS_ID")
        or os.environ.get("TWAK_ACCESS_ID")
        or ""
    )
    hmac_secret = str(
        config.get("hmac_secret")
        or os.environ.get("TRUST_WALLET_HMAC_SECRET")
        or os.environ.get("TWAK_HMAC_SECRET")
        or ""
    )
    credentials_file = config.get("credentials_file")
    if credentials_file and (not access_id or not hmac_secret):
        credentials = json.loads(Path(credentials_file).read_text(encoding="utf-8"))
        access_id = access_id or str(credentials.get("accessId", ""))
        hmac_secret = hmac_secret or str(credentials.get("hmacSecret", ""))
    if not access_id or not hmac_secret:
        raise ValueError(
            "Trust Wallet requires access_id/hmac_secret, TWAK environment variables, "
            "or a credentials_file"
        )
    return access_id, hmac_secret


def _coinmarketcap_api_key(config: dict) -> str:
    return str(
        config.get("api_key")
        or os.environ.get("COINMARKETCAP_API_KEY")
        or os.environ.get("CMC_API_KEY")
        or ""
    )


def _coingecko_api_key(config: dict) -> str:
    return str(
        config.get("api_key")
        or os.environ.get("COINGECKO_API_KEY")
        or os.environ.get("CG_API_KEY")
        or ""
    )


def build_sources(config: dict, data_dir: Path) -> list:
    sources = []
    source_config = config.get("sources", {})
    gdelt = source_config.get("gdelt", {})
    if gdelt.get("enabled", True):
        sources.append(
            GdeltSource(
                aliases=config.get("aliases", {}),
                timespan=gdelt.get("timespan", "6h"),
                cache_file=Path(gdelt["cache_file"]) if gdelt.get("cache_file") else None,
                cooldown_seconds=int(gdelt.get("cooldown_seconds", 3600)),
                cache_max_age_seconds=int(gdelt.get("cache_max_age_seconds", 21600)),
            )
        )
    bnb_agent_news = source_config.get("bnb_agent_news", {})
    if bnb_agent_news.get("enabled", False):
        sources.append(
            BnbAgentNewsSource(
                base_url=bnb_agent_news.get("base_url", "http://127.0.0.1:8003"),
                aliases=config.get("aliases", {}),
                max_results=int(bnb_agent_news.get("max_results", 10)),
                source_quality=float(bnb_agent_news.get("source_quality", 0.75)),
            )
        )
    trust_wallet = source_config.get("trust_wallet", {})
    if trust_wallet.get("enabled", False):
        access_id, hmac_secret = _trust_wallet_credentials(trust_wallet)
        sources.append(
            TrustWalletSource(
                access_id=access_id,
                hmac_secret=hmac_secret,
                asset_ids=config.get("trust_wallet_asset_ids", {}),
            )
        )
    coinmarketcal = source_config.get("coinmarketcal", {})
    if coinmarketcal.get("enabled", False):
        sources.append(
            CoinMarketCalSource(
                api_key=coinmarketcal["api_key"],
                base_url=coinmarketcal.get(
                    "base_url",
                    "https://developers.coinmarketcal.com/v1",
                ),
                days_ahead=int(coinmarketcal.get("days_ahead", 14)),
            )
        )
    coinmarketcap = source_config.get("coinmarketcap", {})
    if coinmarketcap.get("enabled", False):
        sources.append(
            CoinMarketCapSource(
                api_key=_coinmarketcap_api_key(coinmarketcap),
                base_url=coinmarketcap.get(
                    "base_url",
                    "https://pro-api.coinmarketcap.com",
                ),
                listing_limit=int(coinmarketcap.get("listing_limit", 200)),
                trending_limit=int(coinmarketcap.get("trending_limit", 100)),
                trending_enabled=bool(coinmarketcap.get("trending_enabled", True)),
            )
        )
    coinpaprika = source_config.get("coinpaprika", {})
    if coinpaprika.get("enabled", False):
        sources.append(
            CoinPaprikaSource(
                base_url=coinpaprika.get(
                    "base_url",
                    "https://api.coinpaprika.com/v1",
                )
            )
        )
    coingecko = source_config.get("coingecko", {})
    if coingecko.get("enabled", False):
        sources.append(
            CoinGeckoSource(
                api_key=_coingecko_api_key(coingecko),
                base_url=coingecko.get(
                    "base_url",
                    "https://api.coingecko.com/api/v3",
                ),
                api_key_header=coingecko.get(
                    "api_key_header",
                    "x-cg-demo-api-key",
                ),
                market_limit=int(coingecko.get("market_limit", 250)),
                trending_enabled=bool(coingecko.get("trending_enabled", True)),
            )
        )
    binance = source_config.get("binance_us", {})
    if binance.get("enabled", True):
        sources.append(
            BinanceUsSource(
                base_url=binance.get("base_url", "https://api.binance.us"),
            )
        )
    btc = source_config.get("btc_regime", {})
    if btc.get("enabled", True):
        sources.append(BtcRegimeSource(data_dir=data_dir, timeframe=btc.get("timeframe", "5m")))
    stablecoins = source_config.get("stablecoin_flow", {})
    if stablecoins.get("enabled", True):
        sources.append(
            StablecoinFlowSource(
                endpoint=stablecoins.get(
                    "endpoint",
                    "https://stablecoins.llama.fi/stablecoincharts/all",
                )
            )
        )
    return sources
