from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import pandas as pd

from event_pipeline.confirmation_sources.aggregator import ConfirmationAggregator
from event_pipeline.confirmation_sources.base import ConfirmationObservation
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
from event_pipeline.confirmation_sources.factory import _trust_wallet_credentials
from scripts.collect_confirmation_signals import write_jsonl


class FakeClient:
    def __init__(self, responder):
        self.responder = responder
        self.calls = []

    def request_json(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responder(method, url, kwargs)


class ConfirmationSourceTests(unittest.TestCase):
    def test_aggregator_deduplicates_and_uses_max_risk(self):
        rows = [
            ConfirmationObservation("one", "BTC/USDT", 100, sentiment_score=0.5, risk_score=0.1, external_id="a"),
            ConfirmationObservation("one", "BTC/USDT", 100, sentiment_score=-1.0, risk_score=0.2, external_id="a"),
            ConfirmationObservation("two", "BTC/USDT", 100, sentiment_score=-0.5, risk_score=0.8, external_id="b"),
        ]
        result = ConfirmationAggregator(max_age_seconds=10**12).aggregate(rows)[0]
        self.assertAlmostEqual(result["sentiment_score"], 0.0, places=3)
        self.assertEqual(result["risk_score"], 0.8)
        self.assertEqual(result["source_count"], 2)

    def test_gdelt_normalizes_tone_and_volume(self):
        def respond(method, url, kwargs):
            mode = kwargs["params"]["mode"]
            values = [1, 1, 4] if mode == "TimelineVolRaw" else [2.5]
            return {"timeline": [{"data": [{"value": value} for value in values]}]}

        rows = GdeltSource(client=FakeClient(respond)).collect(["BTC/USDT"])
        self.assertAlmostEqual(rows[0].sentiment_score, 0.25)
        self.assertEqual(rows[0].news_volume_score, 1.0)

    def test_gdelt_uses_cached_observation_during_rate_limit_cooldown(self):
        with tempfile.TemporaryDirectory() as directory:
            cache_file = Path(directory) / "gdelt.json"
            cached = ConfirmationObservation(
                source="gdelt",
                pair="BTC/USDT",
                timestamp=int(time.time()),
                sentiment_score=0.2,
                event_type="news",
            )
            cache_file.write_text(
                json.dumps(
                    {
                        "retry_after": 0,
                        "observations": {"BTC/USDT": cached.to_dict()},
                    }
                ),
                encoding="ascii",
            )

            def rate_limited(*args):
                raise HTTPError("https://example", 429, "rate limited", {}, None)

            source = GdeltSource(
                client=FakeClient(rate_limited),
                cache_file=cache_file,
                cooldown_seconds=60,
            )
            rows = source.collect(["BTC/USDT"])
            saved = json.loads(cache_file.read_text(encoding="ascii"))

        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].metadata["cached"])
        self.assertGreater(saved["retry_after"], int(time.time()))

    def test_bnb_agent_news_maps_search_results(self):
        payload = {
            "success": True,
            "results": [
                {
                    "title": "BNB Chain upgrade drives bullish adoption",
                    "body": "BNB market participants watch the launch.",
                    "url": "https://example.test/bnb",
                    "source": "Example News",
                },
                {
                    "title": "BNB integration expands",
                    "body": "More crypto growth around BNB.",
                    "url": "https://example.test/bnb-2",
                    "source": "Example Wire",
                },
            ],
        }
        client = FakeClient(lambda *args: payload)
        rows = BnbAgentNewsSource(
            base_url="http://agent",
            aliases={"BNB": ["BNB", "BNB Chain"]},
            client=client,
            max_results=5,
        ).collect(["BNB/USDT"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].source, "bnb_agent_news")
        self.assertEqual(rows[0].event_type, "bnb_agent_news")
        self.assertGreater(rows[0].sentiment_score, 0.0)
        self.assertEqual(rows[0].metadata["sdk_boundary"], "direct_read_only")
        self.assertEqual(client.calls[0][2]["body"]["max_results"], 5)

    def test_bnb_agent_news_records_pair_scoped_failure(self):
        def respond(*args):
            raise RuntimeError("server unavailable")

        source = BnbAgentNewsSource(base_url="http://agent", client=FakeClient(respond))
        rows = source.collect(["BTC/USDT"])
        self.assertEqual(rows, [])
        self.assertEqual(source.collection_failures[0]["pair"], "BTC/USDT")

    def test_trust_wallet_maps_trending_and_critical_risk(self):
        def respond(method, url, kwargs):
            if url.endswith("/v1/assets/listings"):
                return {"docs": [{"asset": {"symbol": "BTC"}}]}
            return {"securityInfo": {"riskLevel": "critical"}}

        client = FakeClient(respond)
        rows = TrustWalletSource("id", "secret", {"BTC": "c0"}, client=client).collect(["BTC/USDT"])
        self.assertEqual(len(rows), 2)
        self.assertEqual(max(row.risk_score for row in rows), 1.0)
        self.assertTrue(client.calls[0][2]["headers"]["Authorization"].startswith("HMAC-SHA256 Signature="))

    def test_trust_wallet_isolates_token_risk_failure(self):
        def respond(method, url, kwargs):
            if url.endswith("/v1/assets/listings"):
                return {"docs": [{"asset": {"symbol": "BTC"}}]}
            raise RuntimeError("not found")

        source = TrustWalletSource("id", "secret", {"BTC": "bad"}, client=FakeClient(respond))
        rows = source.collect(["BTC/USDT"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].event_type, "trending")
        self.assertEqual(source.collection_failures[0]["pair"], "BTC/USDT")

    def test_coinmarketcal_maps_unlock_as_risk(self):
        payload = {
            "body": [
                {
                    "id": 1,
                    "coins": [{"symbol": "AAVE"}],
                    "categories": [{"name": "Token Unlock"}],
                    "confidence": 90,
                    "date_event": "2026-06-07T00:00:00Z",
                }
            ]
        }
        rows = CoinMarketCalSource("key", client=FakeClient(lambda *args: payload)).collect(["AAVE/USDT"])
        self.assertEqual(len(rows), 1)
        self.assertLess(rows[0].sentiment_score, 0)
        self.assertGreater(rows[0].risk_score, 0.5)

    def test_coinmarketcap_maps_market_and_trending_context(self):
        def respond(method, url, kwargs):
            if url.endswith("/trending/latest"):
                return {"data": [{"id": 1, "symbol": "BTC"}]}
            return {
                "data": [
                    {
                        "id": 1,
                        "symbol": "BTC",
                        "cmc_rank": 1,
                        "quote": {
                            "USD": {
                                "percent_change_1h": 2.0,
                                "percent_change_24h": 10.0,
                                "volume_24h": 50_000_000_000,
                                "volume_change_24h": 25.0,
                            }
                        },
                    }
                ]
            }

        client = FakeClient(respond)
        rows = CoinMarketCapSource("key", client=client).collect(["BTC/USDT"])
        self.assertEqual(len(rows), 2)
        self.assertGreater(rows[0].sentiment_score, 0.0)
        self.assertGreater(rows[0].news_volume_score, 0.0)
        self.assertEqual(rows[1].event_type, "cmc_trending")
        self.assertEqual(client.calls[0][2]["headers"]["X-CMC_PRO_API_KEY"], "key")

    def test_coinmarketcap_keeps_market_context_when_trending_fails(self):
        def respond(method, url, kwargs):
            if url.endswith("/trending/latest"):
                raise RuntimeError("not available")
            return {
                "data": [
                    {
                        "id": 1027,
                        "symbol": "ETH",
                        "cmc_rank": 2,
                        "quote": {"USD": {}},
                    }
                ]
            }

        source = CoinMarketCapSource("key", client=FakeClient(respond))
        rows = source.collect(["ETH/USDT"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].event_type, "cmc_market")
        self.assertEqual(len(source.collection_failures), 1)

    def test_coinmarketcap_can_disable_plan_restricted_trending(self):
        client = FakeClient(
            lambda *args: {
                "data": [
                    {
                        "id": 1,
                        "symbol": "BTC",
                        "cmc_rank": 1,
                        "quote": {"USD": {}},
                    }
                ]
            }
        )
        rows = CoinMarketCapSource(
            "key",
            client=client,
            trending_enabled=False,
        ).collect(["BTC/USDT"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(rows[0].event_type, "cmc_market")

    def test_coinpaprika_maps_no_key_market_backup(self):
        payload = [
            {
                "id": "btc-bitcoin",
                "symbol": "BTC",
                "rank": 1,
                "quotes": {
                    "USD": {
                        "percent_change_1h": 1.0,
                        "percent_change_24h": 5.0,
                        "volume_24h": 20_000_000_000,
                    }
                },
            }
        ]
        client = FakeClient(lambda *args: payload)
        rows = CoinPaprikaSource(client=client).collect(["BTC/USDT"])
        self.assertEqual(len(rows), 1)
        self.assertGreater(rows[0].sentiment_score, 0.0)
        self.assertEqual(rows[0].event_type, "coinpaprika_market")
        self.assertEqual(client.calls[0][2].get("headers"), None)

    def test_coingecko_maps_market_and_trending_context(self):
        def respond(method, url, kwargs):
            if url.endswith("/search/trending"):
                return {"coins": [{"item": {"symbol": "BTC"}}]}
            return [
                {
                    "id": "bitcoin",
                    "symbol": "btc",
                    "market_cap_rank": 1,
                    "price_change_percentage_1h_in_currency": 1.0,
                    "price_change_percentage_24h": 6.0,
                    "total_volume": 30_000_000_000,
                }
            ]

        client = FakeClient(respond)
        rows = CoinGeckoSource("key", client=client).collect(["BTC/USDT"])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].event_type, "coingecko_market")
        self.assertEqual(rows[1].event_type, "coingecko_trending")
        self.assertGreater(rows[0].sentiment_score, 0.0)
        self.assertEqual(
            client.calls[0][2]["headers"]["x-cg-demo-api-key"],
            "key",
        )

    def test_coingecko_keeps_market_context_when_trending_fails(self):
        def respond(method, url, kwargs):
            if url.endswith("/search/trending"):
                raise RuntimeError("not available")
            return [
                {
                    "id": "ethereum",
                    "symbol": "eth",
                    "market_cap_rank": 2,
                    "price_change_percentage_24h": 0.0,
                }
            ]

        source = CoinGeckoSource("key", client=FakeClient(respond))
        rows = source.collect(["ETH/USDT"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].event_type, "coingecko_market")
        self.assertEqual(len(source.collection_failures), 1)

    def test_binance_us_computes_spot_structure(self):
        def respond(method, url, kwargs):
            if url.endswith("/depth"):
                return {"bids": [["100", "2"]], "asks": [["100.1", "1"]]}
            return {"priceChangePercent": "10", "quoteVolume": "100000000", "closeTime": 10}

        rows = BinanceUsSource(client=FakeClient(respond)).collect(["ETH/USDT"])
        self.assertEqual(len(rows), 1)
        self.assertGreater(rows[0].trending_score, 0.8)
        self.assertLess(rows[0].risk_score, 0.2)

    def test_stablecoin_flow_detects_expansion(self):
        payload = [
            {"date": index, "totalCirculatingUSD": {"peggedUSD": 100 + index}}
            for index in range(8)
        ]
        rows = StablecoinFlowSource(client=FakeClient(lambda *args: payload)).collect(["BTC/USDT"])
        self.assertGreater(rows[0].sentiment_score, 0)
        self.assertEqual(rows[0].risk_score, 0)

    def test_btc_regime_reads_local_feather(self):
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            frame = pd.DataFrame(
                {
                    "date": pd.date_range("2026-01-01", periods=300, freq="5min", tz="UTC"),
                    "close": [100 + index * 0.1 for index in range(300)],
                }
            )
            frame.to_feather(data_dir / "BTC_USDT-5m.feather")
            rows = BtcRegimeSource(data_dir).collect(["AAVE/USDT"])
        self.assertEqual(len(rows), 1)
        self.assertGreater(rows[0].sentiment_score, 0)

    def test_trust_wallet_credentials_load_from_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "credentials.json"
            path.write_text(
                json.dumps({"accessId": "access", "hmacSecret": "secret"}),
                encoding="ascii",
            )
            with patch.dict(os.environ, {}, clear=True):
                credentials = _trust_wallet_credentials({"credentials_file": str(path)})
        self.assertEqual(credentials, ("access", "secret"))

    def test_snapshot_jsonl_write_replaces_existing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.jsonl"
            path.write_text('{"old":true}\n', encoding="ascii")
            write_jsonl(path, [{"pair": "BTC/USDT"}])
            self.assertEqual(
                path.read_text(encoding="ascii"),
                '{"pair":"BTC/USDT"}\n',
            )


if __name__ == "__main__":
    unittest.main()
