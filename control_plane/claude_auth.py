"""Claude OAuth session health + proactive token refresh.

The AI router (control_plane/ai_router.py) and the watchdog escalation path both
shell out to the `claude` CLI, which authenticates with an OAuth session stored
in ~/.claude/.credentials.json. That session holds a short-lived access token
(claudeAiOauth.expiresAt) and a long-lived refresh token. The CLI refreshes the
access token on use — but only when it is actually invoked. If nothing calls it
while the token lapses, the next router call fails and silently falls back to the
rule-based decision ("Claude unavailable").

This module lets the watchdog proactively refresh the access token *before* it
expires (by making one cheap CLI call near expiry, which forces the CLI to mint
a fresh token and write it back), and detect the one case automation cannot fix:
the refresh token itself is dead, so a human must run `claude login`.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import time

# Refresh once the access token is within this many seconds of expiry.
REFRESH_MARGIN_SEC = 1800  # 30 min


def _home() -> Path:
    return Path(os.environ.get("HOME", "/home/trashpanda"))


def _credentials_path() -> Path:
    return _home() / ".claude" / ".credentials.json"


def _claude_bin() -> str | None:
    cand = _home() / ".local/bin/claude"
    if cand.exists():
        return str(cand)
    return shutil.which("claude")


def read_token() -> dict:
    """Return {found, expires_at, seconds_left, expired, near_expiry}."""
    path = _credentials_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"found": False}
    oauth = data.get("claudeAiOauth", {}) if isinstance(data, dict) else {}
    expires_ms = oauth.get("expiresAt")
    if not isinstance(expires_ms, (int, float)):
        return {"found": True, "expires_at": None}
    expires_at = expires_ms / 1000.0 if expires_ms > 1e12 else float(expires_ms)
    seconds_left = int(expires_at - time.time())
    return {
        "found": True,
        "expires_at": int(expires_at),
        "seconds_left": seconds_left,
        "expired": seconds_left <= 0,
        "near_expiry": seconds_left <= REFRESH_MARGIN_SEC,
        "subscription": oauth.get("subscriptionType", ""),
    }


def _probe_cli(timeout: int = 45) -> tuple[bool, str]:
    """Run a minimal `claude -p` call. This both verifies availability and, when
    the access token is near/at expiry, causes the CLI to refresh it on disk.
    Returns (ok, detail)."""
    binary = _claude_bin()
    if not binary:
        return False, "claude CLI not found"
    env = {**os.environ, "HOME": str(_home())}
    try:
        proc = subprocess.run(
            [binary, "-p", "ok", "--model", "haiku",
             "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'],
            capture_output=True, text=True, timeout=timeout,
            env=env, stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return False, "claude CLI timed out"
    except (subprocess.SubprocessError, OSError) as exc:
        return False, f"claude CLI error: {exc}"
    if proc.returncode == 0:
        return True, "ok"
    err = (proc.stderr or proc.stdout or "").strip().lower()
    # Heuristics for an auth failure that requires interactive re-login.
    if any(s in err for s in ("login", "unauthor", "authenticat", "expired", "oauth", "credential")):
        return False, "login_required"
    return False, (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:300]


def ensure_fresh(*, force: bool = False) -> dict:
    """Proactively keep the Claude OAuth access token valid.

    Refreshes (via one CLI call) when the token is expired/near expiry, or when
    forced. Returns a status dict suitable for embedding in service_health.json:
      status: ok | refreshed | login_required | unavailable | unknown
    """
    tok = read_token()
    now = int(time.time())
    base = {"checked_at": now, "token": tok}

    if not tok.get("found"):
        # No credentials on disk at all → must log in.
        ok, detail = _probe_cli()
        if ok:
            return {**base, "status": "ok", "detail": "authenticated (no expiry metadata)"}
        return {**base, "status": "login_required",
                "detail": "no credentials found — run `claude login`"}

    needs = force or tok.get("near_expiry") or tok.get("expired") or tok.get("expires_at") is None
    if not needs:
        return {**base, "status": "ok",
                "detail": f"token valid for {tok.get('seconds_left', 0) // 60} min"}

    # Near/at expiry (or forced): one CLI call forces a refresh + verifies auth.
    ok, detail = _probe_cli()
    after = read_token()
    if ok:
        advanced = (
            after.get("expires_at") and tok.get("expires_at")
            and after["expires_at"] > tok["expires_at"]
        )
        return {
            **base,
            "token": after,
            "status": "refreshed" if advanced else "ok",
            "detail": "access token refreshed" if advanced else "token still valid",
        }
    if detail == "login_required":
        return {**base, "token": after, "status": "login_required",
                "detail": "OAuth refresh failed — run `claude login` to re-authenticate"}
    return {**base, "token": after, "status": "unavailable", "detail": detail}
