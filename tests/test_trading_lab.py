from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch
import zipfile

from control_plane.lab_service import MAX_BACKTEST_LOG_BYTES, TradingLab


STRATEGY = """
from freqtrade.strategy import DecimalParameter, IStrategy, IntParameter
class EventBreakout(IStrategy):
    timeframe = "5m"
    stoploss = -0.03
    trailing_stop = True
    buy_rsi = IntParameter(20, 60, default=35, space="buy")
    buy_volume = DecimalParameter(1.0, 3.0, default=1.5, space="buy")
"""

LEVEL_RECLAIM_STRATEGY = """
from freqtrade.strategy import IStrategy
class EventLevelReclaim(IStrategy):
    stoploss = -0.02
"""


class TradingLabTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.worker_patch = patch.object(TradingLab, "_start_token_workers", lambda _self: None)
        self.allocation_patch = patch.object(TradingLab, "_start_allocation_manager", lambda _self: None)
        self.worker_patch.start()
        self.allocation_patch.start()
        strategy_dir = self.root / "user_data" / "strategies"
        strategy_dir.mkdir(parents=True)
        (strategy_dir / "event_breakout.py").write_text(STRATEGY, encoding="ascii")
        (strategy_dir / "event_level_reclaim.py").write_text(
            LEVEL_RECLAIM_STRATEGY,
            encoding="ascii",
        )
        data_dir = self.root / "user_data" / "data" / "binanceus"
        data_dir.mkdir(parents=True)
        (data_dir / "BTC_USDT-5m.feather").touch()
        policy_dir = self.root / "user_data" / "signals"
        policy_dir.mkdir(parents=True)
        (policy_dir / "strategy_policy.json").write_text(
            json.dumps(
                {
                    "policy_version": 1,
                    "strategies": {
                        "EventBreakout": {"decision": "promote"}
                    },
                }
            ),
            encoding="ascii",
        )
        self.lab = TradingLab(self.root)

    def tearDown(self):
        self.allocation_patch.stop()
        self.worker_patch.stop()
        self.temporary.cleanup()

    def test_discovers_strategy_pair_and_default_skill(self):
        self.assertEqual(self.lab.strategies()[0]["name"], "EventBreakout")
        self.assertEqual(self.lab.strategies()[0]["category"], "adaptive")
        self.assertEqual(self.lab.strategies()[1]["category"], "level_reclaim")
        self.assertEqual(self.lab.pairs(), ["BTC/USDT"])
        self.assertTrue(self.lab.skills()[0]["enabled"])
        self.assertIn("1d", self.lab.state()["timeframes"])
        self.assertNotIn("3m", self.lab.state()["timeframes"])

    def test_add_and_toggle_custom_skill(self):
        skill = self.lab.add_skill(
            {
                "name": "Fast Breakout",
                "description": "A bounded breakout variant.",
                "strategy": "EventBreakout",
            }
        )
        self.assertTrue(skill["enabled"])
        toggled = self.lab.set_skill_enabled(skill["id"], False)
        self.assertFalse(toggled["enabled"])

    def test_skill_detail_and_manifest_are_retrievable(self):
        skill = next(row for row in self.lab.skills() if row["strategy"] == "EventBreakout")
        detail = self.lab.skill_detail(skill["id"])
        manifest = self.lab.skill_manifest(skill["id"])
        self.assertEqual(detail["strategy_metadata"]["stop_loss_pct"], 3.0)
        control_names = {
            row["name"] for row in detail["strategy_metadata"]["controls"]
        }
        self.assertIn("buy_rsi", control_names)
        self.assertIn("trailing_stop", control_names)
        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(manifest["strategy"], "EventBreakout")
        self.assertEqual(detail["manifest_url"], f"/api/skills/{skill['id']}/manifest")

    def test_strategy_controls_can_be_saved_and_reset(self):
        updated = self.lab.update_strategy_controls(
            {
                "strategy": "EventBreakout",
                "values": {"buy_rsi": 42, "buy_volume": 2.0, "trailing_stop": False},
            }
        )
        overrides = updated["control_overrides"]
        self.assertEqual(overrides["buy_rsi"], 42)
        self.assertEqual(overrides["buy_volume"], 2.0)
        self.assertFalse(overrides["trailing_stop"])
        reset = self.lab.reset_strategy_controls("EventBreakout")
        self.assertEqual(reset["control_overrides"], {})

    def test_strategy_controls_reject_out_of_range_values(self):
        with self.assertRaisesRegex(ValueError, "above maximum"):
            self.lab.update_strategy_controls(
                {"strategy": "EventBreakout", "values": {"buy_rsi": 80}}
            )

    def test_stacks_track_paper_and_live_candidates(self):
        stacks = self.lab.add_strategy_to_stack(
            {"strategy": "EventBreakout", "mode": "paper"}
        )
        paper = next(row for row in stacks["paper"] if row["stack_id"] == "paper-default")
        self.assertIn("EventBreakout", paper["strategies"])
        stacks = self.lab.add_strategy_to_stack(
            {"strategy": "EventBreakout", "mode": "live"}
        )
        live = next(row for row in stacks["live"] if row["stack_id"] == "live-default")
        self.assertTrue(live["live_execution_blocked"])
        self.assertEqual(
            live["execution_boundary"],
            "twak_requires_control_plane_authorization",
        )

    def test_stack_upsert_edits_skills_indicators_and_conflict_policy(self):
        skill = next(row for row in self.lab.skills() if row["strategy"] == "EventBreakout")
        stacks = self.lab.upsert_stack(
            {
                "stack_id": "paper-breakout",
                "name": "Paper Breakout",
                "mode": "paper",
                "enabled": True,
                "strategies": ["EventLevelReclaim"],
                "skills": [skill["id"]],
                "conflict_policy": "ranked",
                "indicator_overrides": {
                    "rsi": {
                        "enabled": True,
                        "level": 42,
                        "weight": 1.25,
                        "direction": "above",
                    }
                },
            }
        )
        stack = next(row for row in stacks["paper"] if row["stack_id"] == "paper-breakout")
        self.assertEqual(stack["conflict_policy"], "ranked")
        self.assertIn("EventBreakout", stack["strategies"])
        self.assertEqual(stack["indicator_overrides"]["rsi"]["level"], 42)

    def test_delete_stack_removes_saved_stack(self):
        self.lab.upsert_stack(
            {
                "stack_id": "paper-breakout",
                "name": "Paper Breakout",
                "mode": "paper",
                "strategies": ["EventBreakout"],
            }
        )
        stacks = self.lab.delete_stack("paper-breakout")
        self.assertFalse(
            any(row["stack_id"] == "paper-breakout" for row in stacks["stacks"])
        )

    def test_stack_evaluator_emits_candidate_passport(self):
        route_dir = self.root / "user_data" / "signals" / "router"
        route_dir.mkdir(parents=True)
        (route_dir / "route_snapshot.json").write_text(
            json.dumps(
                {
                    "generated_at": 100,
                    "market_data_at": 99,
                    "timeframe": "5m",
                    "routes": {
                        "BTC/USDT": {
                            "EventBreakout": {
                                "action": "enable",
                                "reason": "route_enabled",
                                "policy_decision": "promote",
                                "final_score": 0.81,
                                "context_score": 0.5,
                                "price_action_score": 0.3,
                                "price_action_occurrences": 25,
                                "confirmation_score": 0.2,
                                "matched_event_names": ["event_rsi_reclaim_50"],
                                "active_event_names": ["event_rsi_reclaim_50"],
                            }
                        }
                    },
                }
            ),
            encoding="ascii",
        )
        (self.root / "user_data" / "signals" / "key_levels.json").write_text(
            json.dumps(
                {
                    "pairs": [
                        {
                            "pair": "BTC/USDT",
                            "current_price": 100,
                            "level_count": 3,
                            "market_data_at": 99,
                            "confirmation": {
                                "confirmed": True,
                                "direction": "long",
                                "state": "support_bounce",
                                "conviction": 0.8,
                            },
                        }
                    ]
                }
            ),
            encoding="ascii",
        )
        self.lab.upsert_stack(
            {
                "stack_id": "paper-breakout",
                "name": "Paper Breakout",
                "mode": "paper",
                "strategies": ["EventBreakout"],
                "conflict_policy": "ranked",
                "indicator_overrides": {
                    "rsi": {"enabled": True, "level": 50, "direction": "above"}
                },
            }
        )
        evaluation = self.lab.run_stack_evaluator()
        passport = next(
            row for row in evaluation["passports"]
            if row["stack_id"] == "paper-breakout" and row["pair"] == "BTC/USDT"
        )
        self.assertEqual(passport["action"], "paper_candidate")
        self.assertEqual(passport["eligible_vote_count"], 1)
        self.assertEqual(passport["conflicts"], [])

    def test_stack_evaluator_suppresses_unconfirmed_key_level(self):
        route_dir = self.root / "user_data" / "signals" / "router"
        route_dir.mkdir(parents=True)
        (route_dir / "route_snapshot.json").write_text(
            json.dumps(
                {
                    "timeframe": "5m",
                    "routes": {
                        "BTC/USDT": {
                            "EventBreakout": {
                                "action": "enable",
                                "policy_decision": "promote",
                                "final_score": 0.8,
                                "price_action_score": 0.4,
                                "price_action_occurrences": 20,
                                "matched_event_names": ["event_rsi_reclaim_50"],
                            }
                        }
                    },
                }
            ),
            encoding="ascii",
        )
        (self.root / "user_data" / "signals" / "key_levels.json").write_text(
            json.dumps(
                {
                    "pairs": [
                        {
                            "pair": "BTC/USDT",
                            "confirmation": {"confirmed": False, "state": "none"},
                        }
                    ]
                }
            ),
            encoding="ascii",
        )
        self.lab.upsert_stack(
            {
                "stack_id": "paper-breakout",
                "name": "Paper Breakout",
                "mode": "paper",
                "strategies": ["EventBreakout"],
                "conflict_policy": "ranked",
            }
        )
        evaluation = self.lab.run_stack_evaluator()
        passport = next(
            row for row in evaluation["passports"]
            if row["stack_id"] == "paper-breakout" and row["pair"] == "BTC/USDT"
        )
        self.assertEqual(passport["action"], "suppress")
        self.assertIn("key_level_unconfirmed", passport["conflicts"])

    def test_skill_url_rejects_local_network(self):
        with patch(
            "control_plane.lab_service.socket.getaddrinfo",
            return_value=[(None, None, None, None, ("127.0.0.1", 443))],
        ):
            with self.assertRaisesRegex(ValueError, "private or local"):
                self.lab.import_skill_url("https://localhost/skill.json")

    @patch("control_plane.lab_service.build_opener")
    @patch(
        "control_plane.lab_service.socket.getaddrinfo",
        return_value=[(None, None, None, None, ("93.184.216.34", 443))],
    )
    def test_imports_data_only_https_skill_manifest(self, _resolve, build_opener):
        response = Mock()
        response.headers.get_content_type.return_value = "application/json"
        response.read.return_value = json.dumps(
            {
                "schema_version": 1,
                "name": "Remote Breakout",
                "description": "A portable data-only capability manifest.",
                "strategy": "EventBreakout",
                "category": "breakout",
                "enabled": True,
            }
        ).encode("ascii")
        build_opener.return_value.open.return_value = response
        skill = self.lab.import_skill_url("https://example.com/skill.json")
        self.assertEqual(skill["source"], "https_manifest")
        self.assertEqual(skill["strategy"], "EventBreakout")

    def test_disabling_last_linked_skill_sets_router_veto(self):
        skill = next(
            row for row in self.lab.skills()
            if row["strategy"] == "EventBreakout"
        )
        self.lab.set_skill_enabled(skill["id"], False)
        policy = json.loads(self.lab.strategy_policy_path.read_text(encoding="ascii"))
        self.assertFalse(policy["strategies"]["EventBreakout"]["skill_enabled"])

    def test_skill_flow_defaults_to_auto_pair_workflow(self):
        flow = self.lab.skill_flow()
        self.assertEqual(flow["mode"], "auto")
        self.assertEqual(flow["selected_pair"], "BTC/USDT")
        self.assertIn("route_matrix", flow["effective_stages"])
        self.assertGreaterEqual(len(flow["stage_definitions"]), 6)

    def test_skill_flow_auto_uses_router_policy_proposals(self):
        self.lab.router_policy_proposals_path.write_text(
            json.dumps(
                {
                    "proposals": [
                        {
                            "pair": "BTC/USDT",
                            "strategy": "EventBreakout",
                            "decision": "promote",
                            "score_multiplier": 1.7,
                            "reason": "paper_memory_positive_win_rate_and_pnl",
                        }
                    ]
                }
            ),
            encoding="ascii",
        )
        flow = self.lab.skill_flow()
        rows = [
            row
            for row in flow["effective_stages"]["route_matrix"]
            if row["strategy"] == "EventBreakout"
        ]
        self.assertEqual(rows[0]["decision"], "promote")
        self.assertEqual(rows[0]["score_multiplier"], 1.7)
        self.assertIn("auto_proposal", rows[0]["reason"])

    def test_skill_flow_manual_update_persists_ranked_stage_layout(self):
        skill = next(row for row in self.lab.skills() if row["strategy"] == "EventBreakout")
        flow = self.lab.update_skill_flow(
            {
                "mode": "manual",
                "selected_pair": "BTC/USDT",
                "stages": {
                    "price_action": [skill["id"]],
                },
            }
        )
        self.assertEqual(flow["mode"], "manual")
        self.assertEqual(flow["effective_stages"]["price_action"][0]["skill_id"], skill["id"])
        saved = json.loads(self.lab.skill_flow_path.read_text(encoding="ascii"))
        self.assertEqual(saved["stages"]["price_action"], [skill["id"]])

    def test_skill_flow_rejects_unknown_stage_or_skill(self):
        skill = next(row for row in self.lab.skills() if row["strategy"] == "EventBreakout")
        with self.assertRaisesRegex(ValueError, "unknown skill flow stage"):
            self.lab.update_skill_flow(
                {
                    "mode": "manual",
                    "selected_pair": "BTC/USDT",
                    "stages": {"fake_stage": [skill["id"]]},
                }
            )
        with self.assertRaisesRegex(ValueError, "unknown trading skill"):
            self.lab.update_skill_flow(
                {
                    "mode": "manual",
                    "selected_pair": "BTC/USDT",
                    "stages": {"price_action": ["missing-skill"]},
                }
            )

    def test_backtest_rejects_unknown_inputs(self):
        with self.assertRaisesRegex(ValueError, "unknown strategy"):
            self.lab.start_backtest(
                {
                    "strategy": "Nope",
                    "timeframe": "5m",
                    "timerange": "20260101-20260201",
                    "pairs": ["BTC/USDT"],
                }
            )
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.lab.start_backtest(
                {
                    "strategy": "EventBreakout",
                    "timeframe": "5m",
                    "timerange": "20260101-20260201",
                    "pairs": ["FAKE/USDT"],
                }
            )

    @patch("control_plane.lab_service.subprocess.Popen")
    def test_backtest_builds_bounded_freqtrade_command(self, popen):
        process = popen.return_value
        process.wait.return_value = 0
        job = self.lab.start_backtest(
            {
                "strategy": "EventBreakout",
                "timeframe": "5m",
                "timerange": "20260101-20260201",
                "pairs": ["BTC/USDT"],
            }
        )
        command = popen.call_args.args[0]
        self.assertEqual(job["status"], "running")
        self.assertIn("backtesting", command)
        self.assertIn("EventBreakout", command)
        self.assertIn("BTC/USDT", command)
        self.assertIn("night-watch", " ".join(command))
        self.assertIn("run_date", job)
        self.assertIn(job["job_id"], job["result_directory"])

    def test_reports_recursively_catalog_pair_strategy_and_run_date(self):
        nested = self.lab.results_dir / "archive" / "2026-06-08"
        nested.mkdir(parents=True)
        artifact = nested / "sample.zip"
        payload = {
            "strategy": {
                "EventBreakout": {
                    "pairlist": ["BTC/USDT"],
                    "timerange": "20260101-20260201",
                    "total_trades": 2,
                    "wins": 1,
                    "losses": 1,
                    "daily_profit": [],
                    "results_per_pair": [],
                    "exit_reason_summary": [],
                }
            }
        }
        with zipfile.ZipFile(artifact, "w") as archive:
            archive.writestr("sample.json", json.dumps(payload))
        reports = self.lab.reports()
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["strategy"], "EventBreakout")
        self.assertEqual(reports[0]["pairs"], ["BTC/USDT"])
        self.assertEqual(reports[0]["collection"], "archive/2026-06-08")
        self.assertRegex(reports[0]["run_date"], r"^\d{4}-\d{2}-\d{2}$")

    def test_delete_report_removes_only_cataloged_zip_and_metadata(self):
        self.lab.results_dir.mkdir(parents=True, exist_ok=True)
        artifact = self.lab.results_dir / "sample.zip"
        metadata = self.lab.results_dir / "sample.meta.json"
        payload = {
            "strategy": {
                "EventBreakout": {
                    "pairlist": ["BTC/USDT"],
                    "daily_profit": [],
                    "results_per_pair": [],
                    "exit_reason_summary": [],
                }
            }
        }
        with zipfile.ZipFile(artifact, "w") as archive:
            archive.writestr("sample.json", json.dumps(payload))
        metadata.write_text("{}", encoding="ascii")
        report_id = self.lab.reports()[0]["report_id"]
        result = self.lab.delete_backtest("report", report_id)
        self.assertTrue(result["deleted"])
        self.assertFalse(artifact.exists())
        self.assertFalse(metadata.exists())

    def test_delete_completed_job_preserves_result_directory(self):
        job_id = "0123456789abcdef"
        job_dir = self.lab.jobs_dir / "2026-06-09" / job_id
        job_dir.mkdir(parents=True)
        (job_dir / "job.json").write_text(
            json.dumps({"job_id": job_id, "status": "complete"}),
            encoding="ascii",
        )
        (job_dir / "backtest.log").write_text("done", encoding="ascii")
        result_dir = self.lab.results_dir / "night-watch" / "2026-06-09" / job_id
        result_dir.mkdir(parents=True)
        result = self.lab.delete_backtest("job", job_id)
        self.assertTrue(result["deleted"])
        self.assertFalse(job_dir.exists())
        self.assertTrue(result_dir.exists())

    def test_backtest_log_returns_bounded_tail(self):
        job_id = "1111111111111111"
        job_dir = self.lab.jobs_dir / "2026-06-09" / job_id
        job_dir.mkdir(parents=True)
        log_path = job_dir / "backtest.log"
        log_path.write_bytes(b"a" * MAX_BACKTEST_LOG_BYTES + b"tail")
        (job_dir / "job.json").write_text(
            json.dumps(
                {
                    "job_id": job_id,
                    "status": "running",
                    "strategy": "EventBreakout",
                    "log_path": str(log_path.relative_to(self.root)),
                }
            ),
            encoding="ascii",
        )
        payload = self.lab.backtest_log(job_id)
        self.assertTrue(payload["truncated"])
        self.assertEqual(len(payload["content"].encode("utf-8")), MAX_BACKTEST_LOG_BYTES)
        self.assertTrue(payload["content"].endswith("tail"))

    def test_backtest_log_rejects_path_outside_job_directory(self):
        job_id = "2222222222222222"
        job_dir = self.lab.jobs_dir / "2026-06-09" / job_id
        job_dir.mkdir(parents=True)
        (job_dir / "job.json").write_text(
            json.dumps(
                {
                    "job_id": job_id,
                    "status": "complete",
                    "log_path": "user_data/config.json",
                }
            ),
            encoding="ascii",
        )
        with self.assertRaisesRegex(ValueError, "invalid backtest log path"):
            self.lab.backtest_log(job_id)

    def test_cancel_running_job_signals_tracked_process(self):
        job_id = "3333333333333333"
        job_dir = self.lab.jobs_dir / "2026-06-09" / job_id
        job_dir.mkdir(parents=True)
        job_path = job_dir / "job.json"
        job_path.write_text(
            json.dumps(
                {
                    "job_id": job_id,
                    "status": "running",
                    "log_path": str(
                        (job_dir / "backtest.log").relative_to(self.root)
                    ),
                }
            ),
            encoding="ascii",
        )
        process = Mock()
        process.poll.return_value = None
        self.lab._processes[job_id] = process
        result = self.lab.cancel_backtest(job_id)
        process.terminate.assert_called_once_with()
        self.assertEqual(result["status"], "cancelling")
        self.assertEqual(
            json.loads(job_path.read_text(encoding="ascii"))["status"],
            "cancelling",
        )

    def test_finish_cancelled_job_persists_cancelled_status(self):
        job_id = "4444444444444444"
        job_dir = self.lab.jobs_dir / "2026-06-09" / job_id
        job_dir.mkdir(parents=True)
        job_path = job_dir / "job.json"
        job_path.write_text(
            json.dumps({"job_id": job_id, "status": "cancelling"}),
            encoding="ascii",
        )
        process = Mock()
        process.wait.return_value = -15
        log_handle = Mock()
        self.lab._processes[job_id] = process
        self.lab._finish_job(job_id, process, log_handle)
        job = json.loads(job_path.read_text(encoding="ascii"))
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(job["exit_code"], -15)

    def test_paper_trading_lifecycle_tracks_pnl_and_monitor_container(self):
        self.lab.set_paper_enabled(True)
        position = self.lab.open_paper_position(
            {
                "pair": "BTC/USDT",
                "strategy": "EventLevelReclaim",
                "entry_price": 100.0,
                "notional_usd": 50.0,
                "fingerprint": "event_vwap_reclaim",
            }
        )
        self.assertFalse(position["submits_orders"])
        self.assertEqual(position["monitor_container"]["status"], "configured")
        self.assertEqual(position["websocket"]["stream"], "btcusdt@ticker")

        marked = self.lab.mark_paper_position(position["position_id"], 111.0)
        self.assertAlmostEqual(marked["unrealized_pnl_usd"], 5.5)
        self.assertEqual(marked["actions"][-1]["action"], "take_partial_profit")

        removed = self.lab.remove_paper_position(
            position["position_id"],
            "manual_test_remove",
        )
        self.assertEqual(removed["status"], "removed")
        self.assertEqual(removed["websocket"]["status"], "detached")
        self.assertAlmostEqual(removed["realized_pnl_usd"], 5.5)

    def test_paper_positions_use_separate_sqlite_tables(self):
        self.lab.set_paper_enabled(True)
        position = self.lab.open_paper_position(
            {
                "pair": "BTC/USDT",
                "strategy": "EventLevelReclaim",
                "entry_price": 100.0,
                "notional_usd": 50.0,
            }
        )
        self.assertTrue(self.lab.paper_db.exists())
        with closing(sqlite3.connect(self.lab.paper_db)) as connection:
            row_count = connection.execute(
                "SELECT COUNT(*) FROM paper_positions WHERE position_id = ?",
                (position["position_id"],),
            ).fetchone()[0]
            event_count = connection.execute(
                "SELECT COUNT(*) FROM paper_events WHERE type = ?",
                ("paper_position_opened",),
            ).fetchone()[0]
        self.assertEqual(row_count, 1)
        self.assertEqual(event_count, 1)
        self.assertNotEqual(self.lab.paper_db, self.lab.trade_db)

    @patch("control_plane.lab_service.subprocess.run")
    def test_paper_kill_switch_blocks_paper_opens(self, run):
        self.lab.set_paper_enabled(True)
        state = self.lab.set_paper_kill_switch(True)
        self.assertTrue(state["settings"]["paper_kill_switch"])
        self.assertFalse(state["settings"]["enabled"])
        run.assert_not_called()
        with self.assertRaisesRegex(ValueError, "kill switch"):
            self.lab.open_paper_position(
                {
                    "pair": "BTC/USDT",
                    "strategy": "EventLevelReclaim",
                    "entry_price": 100.0,
                    "notional_usd": 50.0,
                }
            )

    def test_paper_trading_can_clear_all_open_positions(self):
        self.lab.set_paper_enabled(True)
        first = self.lab.open_paper_position(
            {
                "pair": "BTC/USDT",
                "strategy": "EventLevelReclaim",
                "entry_price": 100.0,
                "notional_usd": 25.0,
            }
        )
        second = self.lab.open_paper_position(
            {
                "pair": "BTC/USDT",
                "strategy": "EventBreakout",
                "entry_price": 200.0,
                "notional_usd": 25.0,
            }
        )
        self.assertNotEqual(first["position_id"], second["position_id"])
        state = self.lab.clear_paper_positions()
        self.assertEqual(state["summary"]["open_positions"], 0)
        self.assertEqual(state["summary"]["closed_positions"], 2)

    @patch("control_plane.lab_service.subprocess.run")
    def test_paper_monitor_starts_dedicated_container(self, run):
        run.return_value.returncode = 0
        run.return_value.stdout = "container-hash\n"
        run.return_value.stderr = ""
        self.lab.set_paper_enabled(True)
        position = self.lab.open_paper_position(
            {
                "pair": "BTC/USDT",
                "strategy": "EventLevelReclaim",
                "entry_price": 100.0,
                "notional_usd": 50.0,
            }
        )
        monitored = self.lab.start_paper_monitor(position["position_id"])
        command = run.call_args.args[0]
        self.assertEqual(command[:4], ["docker", "compose", "run", "-d"])
        self.assertIn("paper-position-monitor", command)
        self.assertIn(position["position_id"], " ".join(command))
        self.assertEqual(monitored["monitor_container"]["status"], "running")
        self.assertEqual(monitored["websocket"]["status"], "running")

    def test_router_policy_update_supports_pair_fingerprint_overrides(self):
        policy = self.lab.update_router_policy(
            {
                "pair": "BTC/USDT",
                "strategy": "EventLevelReclaim",
                "decision": "promote",
                "score_multiplier": 1.25,
                "promote_fingerprints": ["event_vwap_reclaim"],
                "demote_fingerprints": "event_failed_breakdown_reclaim",
                "notes": "Prefer VWAP reclaim for BTC while watching failed breakdowns.",
            }
        )
        override = policy["pair_overrides"]["BTC/USDT"]["EventLevelReclaim"]
        self.assertEqual(override["decision"], "promote")
        self.assertEqual(override["score_multiplier"], 1.25)
        self.assertEqual(override["promote_fingerprints"], ["event_vwap_reclaim"])
        self.assertEqual(
            override["demote_fingerprints"],
            ["event_failed_breakdown_reclaim"],
        )

    def test_auto_router_policy_writes_memory_and_proposals(self):
        route_dir = self.root / "user_data" / "signals" / "router"
        route_dir.mkdir(parents=True, exist_ok=True)
        (route_dir / "route_snapshot.json").write_text(
            json.dumps(
                {
                    "routes": {
                        "BTC/USDT": {
                            "EventLevelReclaim": {
                                "action": "enable",
                                "reason": "positive_context_with_active_event",
                                "matched_event_names": ["event_vwap_reclaim"],
                                "active_event_names": ["event_vwap_reclaim"],
                                "final_score": 0.4,
                                "price_action_score": 0.3,
                                "confirmation_score": 0.1,
                            }
                        }
                    }
                }
            ),
            encoding="ascii",
        )
        positions = []
        for index in range(3):
            positions.append(
                {
                    "position_id": f"{index:016x}",
                    "status": "removed",
                    "pair": "BTC/USDT",
                    "strategy": "EventLevelReclaim",
                    "entry_price": 100.0,
                    "mark_price": 111.0,
                    "quantity": 1.0,
                    "realized_pnl_usd": 11.0,
                    "fingerprint": "event_vwap_reclaim",
                }
            )
        self.lab.paper_positions_path.write_text(json.dumps(positions), encoding="ascii")
        result = self.lab.run_auto_router_policy(apply=False)
        self.assertEqual(result["proposal_count"], 1)
        proposal = result["proposals"][0]
        self.assertEqual(proposal["decision"], "promote")
        self.assertEqual(proposal["pair"], "BTC/USDT")
        self.assertTrue(list((self.root / "user_data" / "agent" / "router_policy_memory").glob("*.jsonl")))

    def test_auto_signal_whitelist_merges_competition_universe_and_bnb(self):
        competition_path = self.root / "user_data" / "signals" / "competition.json"
        competition_path.write_text(
            json.dumps(
                {
                    "require_token_allowlist": True,
                    "eligible_symbols": ["ETH", "USDT", "USDC", "XRP"],
                }
            ),
            encoding="ascii",
        )
        self.lab.set_paper_auto_signal(
            {
                "enabled": True,
                "pair_whitelist": ["AAVE/USDT"],
            }
        )

        cfg = self.lab._paper_auto_signal_config()

        self.assertIn("BNB/USDT", cfg["pair_whitelist"])
        self.assertIn("ETH/USDT", cfg["pair_whitelist"])
        self.assertIn("USDC/USDT", cfg["pair_whitelist"])
        self.assertIn("AAVE/USDT", cfg["pair_whitelist"])
        self.assertNotIn("USDT/USDT", cfg["pair_whitelist"])
        self.assertTrue(self.lab._competition_pair_allowed("BNB/USDT"))

    def test_router_state_uses_market_structure_sqlite_not_freqtrade_feathers(self):
        from event_pipeline.market_structure.schema import ensure_schema, open_db

        conn = open_db(self.lab.market_structure_db)
        ensure_schema(conn)
        rows = []
        start_ts = 1_700_000_000
        for index in range(220):
            close = 100.0 + index * 0.1
            rows.append(
                (
                    "BNB/USDT",
                    "5m",
                    start_ts + index * 300,
                    close - 0.05,
                    close + 0.2,
                    close - 0.2,
                    close,
                    1000.0 + index,
                    "test",
                )
            )
        conn.executemany(
            """
            INSERT INTO candles
              (pair, timeframe, ts, open, high, low, close, volume, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.execute(
            """
            INSERT INTO level_touches
              (touch_id, pair, timeframe, level_type, level_value, touch_ts,
               close_at_touch, candle_pattern, volume_ratio, regime,
               zone_strength_score, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "touch-bnb",
                "BNB/USDT",
                "5m",
                "support_bounce",
                rows[-1][6] * 0.99,
                rows[-1][2],
                rows[-1][6],
                "hammer",
                1.4,
                "ranging",
                0.72,
                rows[-1][2],
            ),
        )
        conn.commit()
        conn.close()

        state = self.lab._build_router_state_from_market_structure(
            "BNB/USDT",
            "5m",
            level_type="support_bounce",
            fingerprint_data={"edge": 0.2},
            portfolio={"open_positions": 0, "max_open": 5},
        )

        self.assertEqual(state["pair"], "BNB/USDT")
        self.assertEqual(state["current_price"], rows[-1][6])
        self.assertEqual(state["fingerprints"]["edge"], 0.2)
        self.assertEqual(state["portfolio"]["max_open"], 5)
        self.assertIn("rsi", state["indicators"])
        self.assertIn(state["indicators"]["trend_regime"], {"bull", "bear", "neutral"})
        self.assertTrue(state["zone_confirmation"]["confirmed"])
        self.assertEqual(state["zone_confirmation"]["state"], "support_bounce")

    def test_live_position_rejects_non_long_spot_entry_before_live_gate(self):
        with self.assertRaisesRegex(ValueError, "SPOT ONLY"):
            self.lab.open_live_position(
                {
                    "pair": "BNB/USDT",
                    "direction": "short",
                    "confidence": 0.9,
                    "notional_usd": 25.0,
                }
            )


if __name__ == "__main__":
    unittest.main()
