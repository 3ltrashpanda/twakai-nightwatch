from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from event_pipeline.competition_loop import build_competition_loop


class CompetitionLoopTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        (self.root / "user_data" / "agent").mkdir(parents=True)
        (self.root / "user_data" / "signals" / "router").mkdir(parents=True)
        self._write_json(
            "user_data/agent/control_state.json",
            {
                "autonomy_level": "observe",
                "emergency_stop": True,
                "live_execution_authorized": False,
                "execution_provider": "twak",
                "signing_provider": "twak_local_keystore",
            },
        )
        self._write_json(
            "user_data/signals/sources.json",
            {
                "sources": {
                    "bnb_agent_news": {
                        "enabled": True,
                        "base_url": "http://bnb-agent-server:8003",
                    }
                }
            },
        )
        self._write_json(
            "user_data/signals/source_health.json",
            {
                "cycle_id": "cycle",
                "confirmation_age_seconds": 15,
                "source_observation_counts": {
                    "coinmarketcap": 3,
                    "bnb_agent_news": 2,
                },
                "missing_required_sources": [],
                "blocking_failed_sources": [],
            },
        )
        self._write_json("user_data/signals/source_failures.json", [])
        self._write_json(
            "user_data/signals/router/route_snapshot.json",
            {
                "generated_at": 1000,
                "trade_intent_count": 0,
                "routes": {
                    "BTC/USDT": {
                        "EventLevelReclaim": {
                            "action": "suppress",
                            "reason": "nonpositive_context_score",
                            "policy_decision": "promote",
                            "final_score": -0.01,
                            "skill_flow_stage": "price_action",
                        }
                    }
                },
            },
        )

    def tearDown(self):
        self.temporary.cleanup()

    def test_loop_shows_bnb_cmc_and_demo_safe_risk_block(self):
        loop = build_competition_loop(self.root, now=1100)
        stages = {stage["id"]: stage for stage in loop["stages"]}
        self.assertEqual(loop["overall_status"], "blocked")
        self.assertEqual(loop["latest_decision"]["type"], "abstention")
        self.assertEqual(stages["cmc_agent_hub"]["status"], "pass")
        self.assertEqual(stages["bnb_agent_sdk"]["status"], "pass")
        self.assertEqual(stages["risk_gates"]["status"], "block")
        self.assertEqual(stages["twak_preview"]["status"], "block")
        self.assertIn("kill switch", loop["headline"])

    def test_loop_is_preview_ready_with_intent_and_open_risk_gate(self):
        self._write_json(
            "user_data/agent/control_state.json",
            {
                "autonomy_level": "arm",
                "emergency_stop": False,
                "live_execution_authorized": False,
                "execution_provider": "twak",
                "signing_provider": "twak_local_keystore",
            },
        )
        intent = {
            "pair": "BTC/USDT",
            "strategy": "EventLevelReclaim",
            "action": "preview",
            "reason": "approved_intent",
        }
        path = self.root / "user_data" / "signals" / "router" / "trade_intents.jsonl"
        path.write_text(json.dumps(intent) + "\n", encoding="ascii")
        loop = build_competition_loop(self.root, now=1100)
        stages = {stage["id"]: stage for stage in loop["stages"]}
        self.assertEqual(loop["overall_status"], "ready")
        self.assertEqual(loop["latest_decision"]["type"], "trade_intent")
        self.assertEqual(stages["risk_gates"]["status"], "pass")
        self.assertEqual(stages["twak_preview"]["status"], "wait")
        self.assertFalse(stages["twak_preview"]["evidence"]["submits_orders"])

    def _write_json(self, relative_path: str, payload) -> None:
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="ascii")


if __name__ == "__main__":
    unittest.main()
