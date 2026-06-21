from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from control_plane.service import ControlPlane


class ControlPlaneTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        route_dir = self.root / "user_data" / "signals" / "router"
        route_dir.mkdir(parents=True)
        (route_dir / "route_snapshot.json").write_text(
            json.dumps(
                {
                    "generated_at": 100,
                    "market_data_at": 90,
                    "trade_intent_count": 0,
                    "routes": {},
                }
            ),
            encoding="ascii",
        )
        self.control = ControlPlane(self.root)

    def tearDown(self):
        self.temporary.cleanup()

    def test_execute_is_blocked_without_live_authorization(self):
        state = self.control.load_state()
        state.emergency_stop = False
        self.control.save_state(state)
        with self.assertRaisesRegex(ValueError, "live authorization"):
            self.control.set_autonomy("execute")

    def test_arm_is_blocked_by_emergency_stop(self):
        with self.assertRaisesRegex(ValueError, "emergency stop"):
            self.control.set_autonomy("arm")

    def test_emergency_stop_reduces_autonomy_to_pay(self):
        state = self.control.load_state()
        state.autonomy_level = "arm"
        state.emergency_stop = False
        self.control.save_state(state)
        stopped = self.control.set_emergency_stop(True)
        self.assertEqual(stopped.autonomy_level, "pay")

    def test_salary_caps_x402_spending(self):
        state = self.control.load_state()
        state.autonomy_level = "pay"
        state.emergency_stop = False
        self.control.save_state(state)
        self.control.record_x402_spend(
            0.05,
            decision_id="decision",
            resource_url="https://example.com/intelligence",
        )
        with self.assertRaisesRegex(ValueError, "per-call"):
            self.control.record_x402_spend(
                0.06,
                decision_id="decision",
                resource_url="https://example.com/intelligence",
            )
        self.assertEqual(self.control.today_spending()["x402_usd"], 0.05)

    def test_competition_dashboard_tracks_completed_trades(self):
        self.control.append_ledger(
            "trade_execution",
            0.0,
            {"trade_id": "trade-1", "pair": "BTC/USDT"},
        )
        dashboard = self.control.dashboard_state()
        competition = dashboard["competition"]
        self.assertEqual(competition["minimum_reserve_usd"], 1.0)
        self.assertEqual(competition["daily_trade_count"], 1)
        self.assertTrue(competition["daily_trade_requirement_met"])
        self.assertEqual(competition["reserve_status"], "unverified")
        self.assertIn("competition_loop", dashboard)
        self.assertTrue(self.control.competition_loop_path.exists())

    def test_reserve_floor_rejects_outflow_below_one_dollar(self):
        self.assertTrue(self.control.reserve_allows(1.25, 0.25, 1.0))
        self.assertFalse(self.control.reserve_allows(1.25, 0.26, 1.0))

    def test_risk_policy_is_validated_and_persisted(self):
        state = self.control.set_risk_policy(
            {
                "max_risk_per_trade_pct": 0.75,
                "max_open_positions": 3,
                "minimum_confidence": 0.8,
                "max_strategy_stop_loss_pct": 6.0,
            }
        )
        self.assertEqual(state.risk.max_risk_per_trade_pct, 0.75)
        self.assertEqual(state.risk.max_open_positions, 3)
        self.assertEqual(self.control.load_state().risk.minimum_confidence, 0.8)
        self.assertEqual(state.risk.operational_drawdown_stop_pct, 10.0)
        self.assertEqual(state.risk.max_drawdown_pct, 15.0)
        self.assertEqual(state.risk.stop_loss_mode, "strategy_directed")
        self.assertEqual(
            self.control.dashboard_state()["ledger"][0]["type"],
            "risk_policy_change",
        )

    def test_risk_policy_rejects_unsafe_or_unknown_values(self):
        with self.assertRaisesRegex(ValueError, "between"):
            self.control.set_risk_policy({"max_risk_per_trade_pct": 8})
        with self.assertRaisesRegex(ValueError, "unknown"):
            self.control.set_risk_policy({"unlimited_loss": True})
        with self.assertRaisesRegex(ValueError, "unknown"):
            self.control.set_risk_policy({"max_drawdown_pct": 20})
        with self.assertRaisesRegex(ValueError, "between"):
            self.control.set_risk_policy({"operational_drawdown_stop_pct": 16})

    def test_strategy_stop_is_bounded_by_risk_engine(self):
        self.control.set_risk_policy({"max_strategy_stop_loss_pct": 4.0})
        self.assertEqual(self.control.validate_strategy_stop(-2.5), 2.5)
        with self.assertRaisesRegex(ValueError, "exceeds risk ceiling"):
            self.control.validate_strategy_stop(-4.5)

    def test_operational_drawdown_stop_precedes_immutable_ceiling(self):
        self.assertEqual(self.control.validate_projected_drawdown(10.0), 10.0)
        with self.assertRaisesRegex(
            ValueError,
            "operational 10.0% stop; immutable ceiling is 15.0%",
        ):
            self.control.validate_projected_drawdown(10.01)

        state = self.control.set_risk_policy(
            {"operational_drawdown_stop_pct": 12.0}
        )
        self.assertEqual(state.risk.operational_drawdown_stop_pct, 12.0)
        self.assertEqual(self.control.validate_projected_drawdown(12.0), 12.0)

    def test_dashboard_explains_route_suppression_reasons(self):
        self.control.route_path.write_text(
            json.dumps(
                {
                    "routes": {
                        "BTC/USDT": {
                            "EventA": {
                                "action": "suppress",
                                "policy_decision": "quarantine",
                                "reason": "strategy_policy_quarantine",
                            },
                            "EventB": {
                                "action": "suppress",
                                "policy_decision": "promote",
                                "reason": "no_context_fingerprint",
                            },
                        }
                    }
                }
            ),
            encoding="ascii",
        )
        reasons = self.control.dashboard_state()["route"]["reason_counts"]
        self.assertEqual(reasons["strategy_policy_quarantine"], 1)
        self.assertEqual(reasons["no_context_fingerprint"], 1)

    def test_unsigned_heartbeat_persists_control_state(self):
        proof = self.control.create_heartbeat(sign=False)
        self.assertFalse(proof.signed)
        self.assertTrue(self.control.heartbeat_path.exists())
        dashboard = self.control.dashboard_state()
        self.assertEqual(dashboard["heartbeats"][0]["heartbeat_id"], proof.heartbeat_id)

    def test_x402_quote_requires_url(self):
        with self.assertRaisesRegex(ValueError, "URL is required"):
            self.control.quote_x402("")


if __name__ == "__main__":
    unittest.main()
