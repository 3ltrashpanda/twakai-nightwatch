from __future__ import annotations

import json
from pathlib import Path
import subprocess
import time


class CodexAgent:
    def __init__(self, root: Path, control_plane, trading_lab) -> None:
        self.root = root
        self.control_plane = control_plane
        self.trading_lab = trading_lab
        self.agent_dir = root / "user_data" / "agent"
        self.workspace = self.agent_dir / "codex_workspace"
        self.history_path = self.agent_dir / "codex_chat.jsonl"
        self.workspace.mkdir(parents=True, exist_ok=True)

    def status(self) -> dict:
        try:
            result = subprocess.run(
                ["codex", "login", "status"],
                cwd=self.workspace,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {"available": False, "authenticated": False, "provider": "codex"}
        output = f"{result.stdout}\n{result.stderr}".lower()
        return {
            "available": result.returncode == 0,
            "authenticated": result.returncode == 0 and "logged in" in output,
            "provider": "codex_chatgpt_oauth",
        }

    def chat(self, message: str) -> dict:
        message = message.strip()
        if not 1 <= len(message) <= 2000:
            raise ValueError("message must be between 1 and 2000 characters")
        if not self.status()["authenticated"]:
            raise RuntimeError("Codex is not signed in; run codex login on the host")
        snapshot = self._snapshot()
        prompt = (
            "You are TwakAI Night Watch, a concise trading operations analyst. "
            "Answer only from the JSON snapshot below. Never claim to place, approve, "
            "preview, or sign a trade. Do not use tools, inspect files, reveal secrets, "
            "or provide personalized financial advice. Clearly distinguish facts from "
            "recommendations and prioritize the adjustable operational drawdown stop, "
            "immutable 15% ceiling, reserve floor, and execution authorization boundary.\n\n"
            f"OPERATIONAL SNAPSHOT:\n{json.dumps(snapshot, separators=(',', ':'))}\n\n"
            f"OPERATOR MESSAGE:\n{message}"
        )
        try:
            result = subprocess.run(
                [
                    "codex", "exec", "--ephemeral", "--ignore-user-config",
                    "--skip-git-repo-check", "--sandbox", "read-only",
                    "--color", "never", "-C", str(self.workspace), prompt,
                ],
                cwd=self.workspace,
                capture_output=True,
                text=True,
                timeout=75,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError("Codex response timed out") from error
        except OSError as error:
            raise RuntimeError("Codex CLI is unavailable") from error
        if result.returncode != 0:
            error = self._last_nonempty_line(result.stderr) or "Codex request failed"
            raise RuntimeError(error[:300])
        answer = result.stdout.strip()
        if not answer:
            raise RuntimeError("Codex returned an empty response")
        record = {
            "timestamp": int(time.time()),
            "message": message,
            "response": answer,
        }
        with self.history_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        return {**record, "provider": "codex_chatgpt_oauth"}

    def history(self, limit: int = 40) -> list[dict]:
        try:
            lines = self.history_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        rows = []
        for line in lines[-min(limit, 100):]:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return rows

    def _snapshot(self) -> dict:
        control = self.control_plane.dashboard_state()
        lab = self.trading_lab.state()
        state = control.get("state", {})
        return {
            "generated_at": int(time.time()),
            "autonomy": {
                "level": state.get("autonomy_level"),
                "emergency_stop": state.get("emergency_stop"),
                "live_execution_authorized": state.get("live_execution_authorized"),
                "execution_provider": state.get("execution_provider"),
                "signing_provider": state.get("signing_provider"),
            },
            "competition": control.get("competition"),
            "risk": control.get("risk"),
            "route": control.get("route"),
            "salary": control.get("salary"),
            "skills": [
                {
                    "id": row.get("id"),
                    "name": row.get("name"),
                    "strategy": row.get("strategy"),
                    "enabled": row.get("enabled"),
                    "available": row.get("available"),
                }
                for row in lab.get("skills", [])
            ],
            "scanner": lab.get("cmc_scanner_orchestration"),
            "key_levels": {
                key: lab.get("key_levels", {}).get(key)
                for key in (
                    "generated_at",
                    "timeframes",
                    "eligible_count",
                    "evaluated_count",
                    "missing_count",
                    "confirmed_count",
                )
            },
            "key_level_confirmations": [
                {
                    "pair": row.get("pair"),
                    "current_price": row.get("current_price"),
                    "confirmation": row.get("confirmation"),
                    "nearest_levels": row.get("levels", [])[:3],
                }
                for row in lab.get("key_levels", {}).get("pairs", [])
                if row.get("confirmation", {}).get("confirmed")
            ][:20],
            "recent_reports": lab.get("reports", [])[:5],
            "recent_trades": lab.get("ledger", [])[:10],
        }

    @staticmethod
    def _last_nonempty_line(value: str) -> str:
        return next((line.strip() for line in reversed(value.splitlines()) if line.strip()), "")
