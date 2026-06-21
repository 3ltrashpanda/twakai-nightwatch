from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from control_plane.agent_service import CodexAgent


class CodexAgentTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        control = Mock()
        control.dashboard_state.return_value = {
            "state": {
                "autonomy_level": "observe",
                "emergency_stop": True,
                "live_execution_authorized": False,
                "execution_provider": "twak",
                "signing_provider": "twak_local_keystore",
            },
            "competition": {"minimum_reserve_usd": 1.0},
            "risk": {"max_drawdown_pct": 15.0},
            "route": {"route_count": 0},
            "salary": {"daily_salary_usd": 1.0},
        }
        lab = Mock()
        lab.state.return_value = {
            "skills": [{"id": "breakout", "name": "Breakout", "strategy": "EventBreakout", "enabled": True, "available": True}],
            "cmc_scanner_orchestration": {"eligible_count": 147},
            "reports": [],
            "ledger": [],
        }
        self.agent = CodexAgent(self.root, control, lab)

    def tearDown(self):
        self.temporary.cleanup()

    @patch("control_plane.agent_service.subprocess.run")
    def test_chat_uses_ephemeral_read_only_codex_with_existing_oauth(self, run):
        run.side_effect = [
            Mock(returncode=0, stdout="Logged in using ChatGPT", stderr=""),
            Mock(returncode=0, stdout="Risk remains bounded.", stderr=""),
        ]
        response = self.agent.chat("What is the risk state?")
        command = run.call_args_list[1].args[0]
        self.assertIn("--ephemeral", command)
        self.assertIn("read-only", command)
        self.assertIn("--ignore-user-config", command)
        self.assertEqual(response["provider"], "codex_chatgpt_oauth")
        history = [
            json.loads(line)
            for line in self.agent.history_path.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(history[0]["response"], "Risk remains bounded.")

    def test_chat_rejects_oversized_input(self):
        with self.assertRaisesRegex(ValueError, "between 1 and 2000"):
            self.agent.chat("x" * 2001)
