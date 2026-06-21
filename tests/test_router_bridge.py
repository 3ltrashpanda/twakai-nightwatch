from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

import pandas as pd

from event_pipeline.confirmation_history import ConfirmationHistoryStore
from event_pipeline.confirmation_replay import align_snapshots_to_candles
from event_pipeline.confirmation_sources.base import ConfirmationObservation
from event_pipeline.enrichment import JsonlConfirmationProvider
from event_pipeline.workers.event_ingestion import EventIngestionWorker
from event_pipeline.workers.strategy_mapping import DynamicStrategyRouterWorker
from event_pipeline.trade_intents import build_trade_intents
from event_pipeline.pipeline import EventResearchPipeline

STRATEGY_DIR = Path(__file__).resolve().parents[1] / "user_data" / "strategies"
if str(STRATEGY_DIR) not in sys.path:
    sys.path.insert(0, str(STRATEGY_DIR))

from routed_event_strategy import RoutedEventStrategy


class RouterBridgeTests(unittest.TestCase):
    def _router_inputs(self, active_event_score: float):
        context = {
            "trend_regime": "bull",
            "volatility_regime": "normal",
            "volume_regime": "active",
            "cycle_phase": "expansion",
            "cycle_context": "post_discount",
            "trending_identifier": "bull",
            "regression_trend": "up",
            "harmonic_pattern": "none",
            "harmonic_context": "ungated",
        }
        frame = pd.DataFrame(
            [
                {
                    **context,
                    "event_pivot_reclaim": True,
                    "event_failed_breakdown_reclaim": False,
                    "event_vwap_reclaim": False,
                }
            ]
        )
        strategy_fingerprints = pd.DataFrame(
            [
                {
                    "strategy_name": "EventLevelReclaim",
                    "pair": "BTC/USDT",
                    "timeframe": "15m",
                    **context,
                    "supporting_events": 3,
                    "weighted_score": 0.01,
                    "total_occurrences": 100,
                }
            ]
        )
        event_fingerprints = pd.DataFrame(
            [
                {
                    "pair": "BTC/USDT",
                    "timeframe": "15m",
                    "event_name": "event_pivot_reclaim",
                    **context,
                    "occurrences": 20,
                    "score": active_event_score,
                },
                {
                    "pair": "BTC/USDT",
                    "timeframe": "15m",
                    "event_name": "event_failed_breakdown_reclaim",
                    **context,
                    "occurrences": 100,
                    "score": -0.50,
                },
            ]
        )
        confirmations = pd.DataFrame(
            [
                {
                    "pair": "BTC/USDT",
                    "freshness_score": 1.0,
                    "source_count": 3,
                    "relevance_score": 1.0,
                    "source_quality_score": 1.0,
                    "novelty_score": 0.0,
                    "sentiment_score": 0.0,
                    "news_volume_score": 0.0,
                    "trending_score": 0.0,
                    "risk_score": 0.0,
                }
            ]
        )
        return (
            {"BTC/USDT": frame},
            strategy_fingerprints,
            event_fingerprints,
            confirmations,
        )

    def test_router_scores_only_active_price_action_events(self):
        routed = DynamicStrategyRouterWorker().run(
            *self._router_inputs(active_event_score=0.02),
            timeframe="15m",
        )
        route = routed[
            (routed["pair"] == "BTC/USDT")
            & (routed["strategy_name"] == "EventLevelReclaim")
        ].iloc[0]
        self.assertEqual(route["route_action"], "enable")
        self.assertEqual(route["matched_event_names"], "event_pivot_reclaim")
        self.assertAlmostEqual(float(route["price_action_score"]), 0.02)

    def test_router_suppresses_negative_active_price_action(self):
        routed = DynamicStrategyRouterWorker().run(
            *self._router_inputs(active_event_score=-0.02),
            timeframe="15m",
        )
        route = routed[
            (routed["pair"] == "BTC/USDT")
            & (routed["strategy_name"] == "EventLevelReclaim")
        ].iloc[0]
        self.assertEqual(route["route_action"], "suppress")
        self.assertEqual(route["route_reason"], "nonpositive_price_action_score")

    def test_confirmation_cannot_create_route_without_price_action(self):
        frames, strategy_fingerprints, event_fingerprints, confirmations = (
            self._router_inputs(active_event_score=-0.02)
        )
        confirmations.loc[0, "sentiment_score"] = 1.0
        confirmations.loc[0, "trending_score"] = 1.0
        confirmations.loc[0, "news_volume_score"] = 1.0
        routed = DynamicStrategyRouterWorker().run(
            frames,
            strategy_fingerprints,
            event_fingerprints,
            confirmations,
            timeframe="15m",
        )
        route = routed[
            (routed["pair"] == "BTC/USDT")
            & (routed["strategy_name"] == "EventLevelReclaim")
        ].iloc[0]
        self.assertEqual(route["route_action"], "suppress")
        self.assertEqual(route["route_reason"], "nonpositive_price_action_score")

    def test_high_external_risk_vetoes_otherwise_enabled_route(self):
        frames, strategy_fingerprints, event_fingerprints, confirmations = (
            self._router_inputs(active_event_score=0.02)
        )
        confirmations.loc[0, "risk_score"] = 0.8
        routed = DynamicStrategyRouterWorker().run(
            frames,
            strategy_fingerprints,
            event_fingerprints,
            confirmations,
            timeframe="15m",
        )
        route = routed[
            (routed["pair"] == "BTC/USDT")
            & (routed["strategy_name"] == "EventLevelReclaim")
        ].iloc[0]
        self.assertEqual(route["route_action"], "suppress")
        self.assertEqual(route["route_reason"], "external_risk_block")

    def test_router_applies_strategy_policy_veto(self):
        routed = DynamicStrategyRouterWorker().run(
            *self._router_inputs(active_event_score=0.02),
            timeframe="15m",
            strategy_policy={
                "EventLevelReclaim": {
                    "decision": "discard",
                    "total_profit": -0.01,
                    "total_trades": 100,
                }
            },
        )
        route = routed[
            (routed["pair"] == "BTC/USDT")
            & (routed["strategy_name"] == "EventLevelReclaim")
        ].iloc[0]
        self.assertEqual(route["route_action"], "suppress")
        self.assertEqual(route["route_reason"], "strategy_policy_discard")

    def test_trade_entry_rejects_enable_without_price_action_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "routes.json"
            path.write_text(
                json.dumps(
                    {
                        "generated_at": int(time.time()),
                        "market_data_at": int(time.time()),
                        "routes": {
                            "BTC/USDT": {
                                "EventTrendPullback": {"action": "enable"},
                            }
                        },
                    }
                ),
                encoding="ascii",
            )
            strategy = RoutedEventStrategy({})
            strategy.route_file = path
            allowed = strategy.confirm_trade_entry(
                pair="BTC/USDT",
                order_type="limit",
                amount=1.0,
                rate=1.0,
                time_in_force="GTC",
                current_time=None,
                entry_tag="route:EventTrendPullback",
                side="long",
            )
        self.assertFalse(allowed)

    def test_confirmation_provider_drops_stale_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "confirmations.jsonl"
            path.write_text(
                json.dumps(
                    {
                        "pair": "BTC/USDT",
                        "timestamp": int(time.time()) - 120,
                        "sentiment_score": 0.0,
                        "news_volume_score": 0.0,
                        "trending_score": 0.0,
                        "risk_score": 0.0,
                        "source_count": 1,
                    }
                )
                + "\n",
                encoding="ascii",
            )
            frame = JsonlConfirmationProvider(path, max_age_seconds=60).load()
        self.assertTrue(frame.empty)

    def test_trade_entry_requires_fresh_enabled_matching_route(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "routes.json"
            key_level_path = Path(directory) / "key_levels.json"
            key_level_path.write_text(
                json.dumps(
                    {
                        "generated_at": int(time.time()),
                        "pairs": [
                            {
                                "pair": "BTC/USDT",
                                "market_data_at": int(time.time()),
                                "confirmation": {
                                    "state": "breakout_retest",
                                    "confirmed": True,
                                    "direction": "long",
                                },
                            }
                        ],
                    }
                ),
                encoding="ascii",
            )
            path.write_text(
                json.dumps(
                    {
                        "generated_at": int(time.time()),
                        "market_data_at": int(time.time()),
                        "routes": {
                            "BTC/USDT": {
                                "EventTrendPullback": {
                                    "action": "enable",
                                    "policy_decision": "improve",
                                    "price_action_score": 0.01,
                                    "price_action_occurrences": 20,
                                    "matched_event_names": ["event_ema_bull_stack"],
                                },
                            }
                        },
                    }
                ),
                encoding="ascii",
            )
            strategy = RoutedEventStrategy({})
            strategy.route_file = path
            strategy.key_level_file = key_level_path
            strategy.route_max_age_seconds = 60
            allowed = strategy.confirm_trade_entry(
                pair="BTC/USDT",
                order_type="limit",
                amount=1.0,
                rate=1.0,
                time_in_force="GTC",
                current_time=None,
                entry_tag="route:EventTrendPullback",
                side="long",
            )
            denied = strategy.confirm_trade_entry(
                pair="BTC/USDT",
                order_type="limit",
                amount=1.0,
                rate=1.0,
                time_in_force="GTC",
                current_time=None,
                entry_tag="route:EventMeanReversion",
                side="long",
            )
        self.assertTrue(allowed)
        self.assertFalse(denied)

    def test_trade_entry_rejects_route_without_bullish_level_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            route_path = Path(directory) / "routes.json"
            level_path = Path(directory) / "key_levels.json"
            now = int(time.time())
            route_path.write_text(
                json.dumps(
                    {
                        "generated_at": now,
                        "market_data_at": now,
                        "routes": {
                            "BTC/USDT": {
                                "EventTrendPullback": {
                                    "action": "enable",
                                    "policy_decision": "improve",
                                    "price_action_score": 0.01,
                                    "price_action_occurrences": 20,
                                    "matched_event_names": ["event_ema_bull_stack"],
                                }
                            }
                        },
                    }
                ),
                encoding="ascii",
            )
            level_path.write_text(
                json.dumps(
                    {
                        "generated_at": now,
                        "pairs": [
                            {
                                "pair": "BTC/USDT",
                                "market_data_at": now,
                                "confirmation": {
                                    "state": "resistance_rejection",
                                    "confirmed": True,
                                    "direction": "short",
                                },
                            }
                        ],
                    }
                ),
                encoding="ascii",
            )
            strategy = RoutedEventStrategy({})
            strategy.route_file = route_path
            strategy.key_level_file = level_path
            allowed = strategy.confirm_trade_entry(
                pair="BTC/USDT",
                order_type="limit",
                amount=1.0,
                rate=1.0,
                time_in_force="GTC",
                current_time=None,
                entry_tag="route:EventTrendPullback",
                side="long",
            )
        self.assertFalse(allowed)

    def test_trade_entry_rejects_stale_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "routes.json"
            path.write_text(
                json.dumps(
                    {
                        "generated_at": int(time.time()) - 120,
                        "market_data_at": int(time.time()),
                        "routes": {
                            "BTC/USDT": {
                                "EventTrendPullback": {
                                    "action": "enable",
                                    "policy_decision": "improve",
                                    "price_action_score": 0.01,
                                    "price_action_occurrences": 20,
                                    "matched_event_names": ["event_ema_bull_stack"],
                                },
                            }
                        },
                    }
                ),
                encoding="ascii",
            )
            strategy = RoutedEventStrategy({})
            strategy.route_file = path
            strategy.route_max_age_seconds = 60
            allowed = strategy.confirm_trade_entry(
                pair="BTC/USDT",
                order_type="limit",
                amount=1.0,
                rate=1.0,
                time_in_force="GTC",
                current_time=None,
                entry_tag="route:EventTrendPullback",
                side="long",
            )
        self.assertFalse(allowed)

    def test_trade_entry_rejects_stale_market_data(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "routes.json"
            path.write_text(
                json.dumps(
                    {
                        "generated_at": int(time.time()),
                        "market_data_at": int(time.time()) - 120,
                        "routes": {
                            "BTC/USDT": {
                                "EventTrendPullback": {
                                    "action": "enable",
                                    "policy_decision": "improve",
                                    "price_action_score": 0.01,
                                    "price_action_occurrences": 20,
                                    "matched_event_names": ["event_ema_bull_stack"],
                                },
                            }
                        },
                    }
                ),
                encoding="ascii",
            )
            strategy = RoutedEventStrategy({})
            strategy.route_file = path
            strategy.route_max_age_seconds = 60
            strategy.market_data_max_age_seconds = 60
            allowed = strategy.confirm_trade_entry(
                pair="BTC/USDT",
                order_type="limit",
                amount=1.0,
                rate=1.0,
                time_in_force="GTC",
                current_time=None,
                entry_tag="route:EventTrendPullback",
                side="long",
            )
        self.assertFalse(allowed)

    def test_trade_intent_is_built_only_for_mapped_enabled_route(self):
        routed = pd.DataFrame(
            [
                {
                    "pair": "BTC/USDT",
                    "strategy_name": "EventLevelReclaim",
                    "route_action": "enable",
                    "route_reason": "positive_context_with_active_event",
                    "final_score": 0.02,
                    "price_action_score": 0.03,
                    "confirmation_score": 0.1,
                    "active_event_names": "event_pivot_reclaim",
                    "matched_event_names": "event_pivot_reclaim",
                    "price_action_occurrences": 25,
                    "policy_decision": "improve",
                },
                {
                    "pair": "ETH/USDT",
                    "strategy_name": "EventLevelReclaim",
                    "route_action": "suppress",
                    "route_reason": "no_active_event_fingerprint",
                    "final_score": 0.0,
                    "price_action_score": 0.0,
                    "confirmation_score": 0.1,
                    "active_event_names": "",
                    "matched_event_names": "",
                    "price_action_occurrences": 0,
                    "policy_decision": "improve",
                },
            ]
        )
        confirmations = pd.DataFrame(
            [
                {
                    "pair": "BTC/USDT",
                    "timestamp": 900,
                    "source_count": 4,
                    "risk_score": 0.1,
                }
            ]
        )
        config = {
            "trust_wallet_asset_ids": {"BTC": "c0"},
            "bsc_contracts": {"BTC": "0xbtc"},
            "trade_intents": {
                "mode": "paper",
                "max_notional_usd": 10.0,
                "max_slippage_bps": 40,
            },
        }
        intents = build_trade_intents(
            routed,
            confirmations,
            market_data_at=800,
            generated_at=1000,
            config=config,
            competition_config={
                "require_token_allowlist": True,
                "eligible_symbols": ["BTC"],
            },
        )
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0].pair, "BTC/USDT")
        self.assertEqual(intents[0].chain, "bsc")
        self.assertEqual(intents[0].mode, "paper")
        self.assertEqual(intents[0].max_notional_usd, 10.0)
        self.assertEqual(intents[0].evidence["source_count"], 4)

    def test_trade_intent_rejects_symbol_outside_competition_allowlist(self):
        routed = pd.DataFrame(
            [
                {
                    "pair": "BTC/USDT",
                    "strategy_name": "EventLevelReclaim",
                    "route_action": "enable",
                    "route_reason": "positive_context_with_active_event",
                    "final_score": 0.02,
                    "price_action_score": 0.03,
                    "confirmation_score": 0.1,
                    "active_event_names": "event_pivot_reclaim",
                    "matched_event_names": "event_pivot_reclaim",
                    "price_action_occurrences": 25,
                    "policy_decision": "improve",
                }
            ]
        )
        intents = build_trade_intents(
            routed,
            pd.DataFrame(),
            market_data_at=800,
            generated_at=1000,
            config={
                "trust_wallet_asset_ids": {"BTC": "c0"},
                "bsc_contracts": {"BTC": "0xbtc"},
            },
            competition_config={
                "require_token_allowlist": True,
                "eligible_symbols": ["ETH"],
            },
        )
        self.assertEqual(intents, [])

    def test_trade_intent_requires_bsc_and_twak_mapping(self):
        routed = pd.DataFrame(
            [
                {
                    "pair": "BTC/USDT",
                    "strategy_name": "EventLevelReclaim",
                    "route_action": "enable",
                    "route_reason": "positive_context_with_active_event",
                    "final_score": 0.02,
                    "price_action_score": 0.03,
                    "confirmation_score": 0.1,
                    "active_event_names": "event_pivot_reclaim",
                    "matched_event_names": "event_pivot_reclaim",
                    "price_action_occurrences": 25,
                    "policy_decision": "improve",
                }
            ]
        )
        intents = build_trade_intents(
            routed,
            pd.DataFrame(),
            market_data_at=800,
            generated_at=1000,
            config={"trust_wallet_asset_ids": {"BTC": "c0"}},
        )
        self.assertEqual(intents, [])

    def test_pipeline_suppresses_intents_from_stale_market_data(self):
        pipeline = EventResearchPipeline(
            data_dir=Path("/tmp"),
            database_url=None,
            output_dir=Path("/tmp"),
            market_data_max_age_seconds=60,
            trade_intent_config={
                "trust_wallet_asset_ids": {"BTC": "c0"},
                "bsc_contracts": {"BTC": "0xbtc"},
            },
            competition_config_file=None,
        )
        routed = pd.DataFrame(
            [
                {
                    "pair": "BTC/USDT",
                    "strategy_name": "EventLevelReclaim",
                    "route_action": "enable",
                    "route_reason": "positive_context_with_active_event",
                    "final_score": 0.02,
                    "price_action_score": 0.03,
                    "confirmation_score": 0.1,
                    "active_event_names": "event_pivot_reclaim",
                    "matched_event_names": "event_pivot_reclaim",
                    "price_action_occurrences": 25,
                    "policy_decision": "improve",
                }
            ]
        )
        intents = pipeline._build_fresh_trade_intents(
            routed,
            pd.DataFrame(),
            market_data_at=800,
            generated_at=1000,
        )
        self.assertEqual(intents, [])

    def test_skill_flow_suppresses_enabled_route_outside_entry_stage(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            flow_path = root / "skill_flow.json"
            registry_path = root / "skills.json"
            flow_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "mode": "manual",
                        "selected_pair": "BTC/USDT",
                        "stages": {"confirmation_risk": ["level-skill"]},
                    }
                ),
                encoding="ascii",
            )
            registry_path.write_text(
                json.dumps(
                    [
                        {
                            "id": "level-skill",
                            "strategy": "EventLevelReclaim",
                            "enabled": True,
                        }
                    ]
                ),
                encoding="ascii",
            )
            pipeline = EventResearchPipeline(
                data_dir=Path("/tmp"),
                database_url=None,
                output_dir=Path("/tmp"),
                skill_flow_file=flow_path,
                skill_registry_file=registry_path,
            )
            routed = pipeline._apply_skill_flow_policy(self._enabled_route_frame())
        route = routed.iloc[0]
        self.assertEqual(route["route_action"], "suppress")
        self.assertEqual(route["route_reason"], "skill_flow_non_entry_stage")
        self.assertEqual(route["skill_flow_stage"], "confirmation_risk")

    def test_skill_flow_metadata_survives_trade_intent_build(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            flow_path = root / "skill_flow.json"
            registry_path = root / "skills.json"
            flow_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "mode": "manual",
                        "selected_pair": "BTC/USDT",
                        "stages": {"price_action": ["level-skill"]},
                    }
                ),
                encoding="ascii",
            )
            registry_path.write_text(
                json.dumps(
                    [{"id": "level-skill", "strategy": "EventLevelReclaim"}]
                ),
                encoding="ascii",
            )
            pipeline = EventResearchPipeline(
                data_dir=Path("/tmp"),
                database_url=None,
                output_dir=Path("/tmp"),
                skill_flow_file=flow_path,
                skill_registry_file=registry_path,
                trade_intent_config={
                    "trust_wallet_asset_ids": {"BTC": "c0"},
                    "bsc_contracts": {"BTC": "0xbtc"},
                    "trade_intents": {"mode": "paper"},
                },
            )
            routed = pipeline._apply_skill_flow_policy(self._enabled_route_frame())
            intents = pipeline._build_fresh_trade_intents(
                routed,
                pd.DataFrame(),
                market_data_at=990,
                generated_at=1000,
            )
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0].evidence["skill_flow_stage"], "price_action")
        self.assertEqual(intents[0].evidence["risk_gate"]["status"], "passed")

    def test_live_trade_intents_require_control_state_risk_gates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            control_path = root / "control_state.json"
            control_path.write_text(
                json.dumps(
                    {
                        "autonomy_level": "observe",
                        "emergency_stop": True,
                        "live_execution_authorized": False,
                        "execution_provider": "twak",
                        "chain": "bsc",
                        "risk": {"max_slippage_bps": 20},
                    }
                ),
                encoding="ascii",
            )
            pipeline = EventResearchPipeline(
                data_dir=Path("/tmp"),
                database_url=None,
                output_dir=Path("/tmp"),
                control_state_file=control_path,
                trade_intent_config={
                    "trust_wallet_asset_ids": {"BTC": "c0"},
                    "bsc_contracts": {"BTC": "0xbtc"},
                    "trade_intents": {"mode": "live", "chain": "bsc"},
                },
            )
            blocked = pipeline._build_fresh_trade_intents(
                self._enabled_route_frame(),
                pd.DataFrame(),
                market_data_at=990,
                generated_at=1000,
            )
            control_path.write_text(
                json.dumps(
                    {
                        "autonomy_level": "execute",
                        "emergency_stop": False,
                        "live_execution_authorized": True,
                        "execution_provider": "twak",
                        "chain": "bsc",
                        "risk": {"max_slippage_bps": 20},
                    }
                ),
                encoding="ascii",
            )
            allowed = pipeline._build_fresh_trade_intents(
                self._enabled_route_frame(),
                pd.DataFrame(),
                market_data_at=990,
                generated_at=1000,
            )
        self.assertEqual(blocked, [])
        self.assertEqual(len(allowed), 1)
        self.assertEqual(allowed[0].mode, "live")
        self.assertEqual(allowed[0].max_slippage_bps, 20)

    def _enabled_route_frame(self) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "pair": "BTC/USDT",
                    "strategy_name": "EventLevelReclaim",
                    "route_action": "enable",
                    "route_reason": "positive_context_with_active_event",
                    "final_score": 0.02,
                    "context_score": 0.02,
                    "price_action_score": 0.03,
                    "confirmation_score": 0.1,
                    "active_events": 1,
                    "active_event_names": "event_pivot_reclaim",
                    "matched_event_names": "event_pivot_reclaim",
                    "price_action_occurrences": 25,
                    "policy_decision": "improve",
                    "policy_total_profit": 0.0,
                    "policy_total_trades": 0,
                }
            ]
        )

    def test_history_store_is_idempotent_per_cycle(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite"
            store = ConfirmationHistoryStore(path)
            observation = ConfirmationObservation(
                source="test",
                pair="BTC/USDT",
                timestamp=100,
                external_id="one",
            )
            snapshot = {
                "pair": "BTC/USDT",
                "timestamp": 100,
                "sentiment_score": 0.0,
                "news_volume_score": 0.0,
                "trending_score": 0.0,
                "risk_score": 0.0,
                "source_count": 1,
                "relevance_score": 1.0,
                "novelty_score": 0.0,
                "source_quality_score": 1.0,
            }
            for _ in range(2):
                store.append_cycle(
                    cycle_id="cycle",
                    started_at=100,
                    completed_at=101,
                    pairs=["BTC/USDT"],
                    observations=[observation],
                    snapshots=[snapshot],
                    failures=[],
                )
            import sqlite3

            with sqlite3.connect(path) as connection:
                cycle_count = connection.execute(
                    "SELECT COUNT(*) FROM collection_cycles"
                ).fetchone()[0]
                snapshot_count = connection.execute(
                    "SELECT COUNT(*) FROM confirmation_snapshots"
                ).fetchone()[0]
        self.assertEqual(cycle_count, 1)
        self.assertEqual(snapshot_count, 1)

    def test_replay_asof_never_uses_future_snapshot(self):
        candles = pd.DataFrame(
            {
                "candle_timestamp": [100, 200, 300],
                "close": [1.0, 1.1, 1.2],
            }
        )
        snapshots = pd.DataFrame(
            {
                "ingested_at": [150, 250],
                "observed_at": [140, 240],
                "sentiment_score": [0.1, 0.2],
                "news_volume_score": [0.0, 0.0],
                "trending_score": [0.0, 0.0],
                "risk_score": [0.0, 0.0],
                "source_count": [1, 1],
                "relevance_score": [1.0, 1.0],
                "novelty_score": [0.0, 0.0],
                "source_quality_score": [1.0, 1.0],
            }
        )
        replay = align_snapshots_to_candles(candles, snapshots)
        self.assertEqual(replay["ingested_at"].tolist(), [150, 250])
        self.assertFalse(replay["lookahead_violation"].any())

    def test_event_ingestion_uses_unix_seconds_for_millisecond_datetimes(self):
        frame = pd.DataFrame(
            {
                "date": pd.Series(
                    pd.to_datetime(["2026-06-06T18:35:00Z"]).astype("datetime64[ms, UTC]")
                ),
                "close": [100.0],
                "high": [101.0],
                "low": [99.0],
                "event_test": [True],
            }
        )
        occurrences = EventIngestionWorker(("event_test",)).run(
            "BTC/USDT",
            "5m",
            frame,
        )
        self.assertEqual(
            int(occurrences.iloc[0]["timestamp"]),
            int(pd.Timestamp("2026-06-06T18:35:00Z").timestamp()),
        )


if __name__ == "__main__":
    unittest.main()
