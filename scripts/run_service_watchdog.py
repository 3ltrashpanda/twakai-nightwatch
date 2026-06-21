#!/usr/bin/env python3
"""
TwakAI service watchdog / self-heal worker.

Fired by a systemd timer (twakai-watchdog.timer) every couple of minutes. One
pass does the following and then exits:

  1. Checks every expected TwakAI unit with `systemctl --user is-active`.
  2. Probes the control dashboard HTTP endpoint (a unit can be "active" while
     the port is wedged).
  3. Restarts anything that is down (skipping units already restarted too many
     times in a row to avoid a crash-loop hammer).
  4. Persists a public snapshot to user_data/signals/service_health.json which
     the dashboard renders as a health strip + foreground alert.
  5. Escalates to a headless Claude agent when a unit keeps failing after
     auto-restart attempts, so a human-style review can resolve a real fault.

This worker deliberately does NOT depend on the night-watch dashboard so it can
heal it.

Usage:
  bin/python scripts/run_service_watchdog.py [--dry-run] [--no-escalate]
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SIGNALS_DIR = REPO_ROOT / "user_data" / "signals"
HEALTH_PATH = SIGNALS_DIR / "service_health.json"
STATE_PATH = SIGNALS_DIR / "watchdog_state.json"

# Units that must be running. `kind` controls how "healthy" is judged:
#   service — must be is-active == "active"
#   timer   — must be is-active == "active" (the .timer, not the oneshot)
EXPECTED = [
    {"unit": "twakai-market-data.service", "kind": "service", "critical": True},
    {"unit": "twakai-night-watch.service", "kind": "service", "critical": True},
    {"unit": "twakai-signals.service",     "kind": "service", "critical": True},
    {"unit": "twakai-freqtrade.service",   "kind": "service", "critical": False},
    # twakai-watcher is intentionally NOT monitored/auto-restarted — it fired
    # automations incorrectly (executed on creation, ignoring price); keep it
    # disabled until that bug is fixed.
    {"unit": "twakai-key-levels.timer",    "kind": "timer",   "critical": False},
]

# HTTP health probes — (label, url). A non-200 marks the owning unit unhealthy
# even when systemd reports it active.
HTTP_PROBES = [
    {"label": "dashboard", "url": "http://127.0.0.1:8787/api/control/status",
     "owner": "twakai-night-watch.service"},
]

# After this many consecutive failed auto-restarts, escalate to an agent.
ESCALATE_AFTER = 3
# Don't escalate the same unit more often than this (seconds).
ESCALATE_COOLDOWN = 1800
# Stop auto-restarting after this many consecutive failures (crash-loop guard).
RESTART_GIVE_UP = 6


def _systemctl(*args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True, text=True, timeout=timeout,
    )


def _is_active(unit: str) -> str:
    try:
        return _systemctl("is-active", unit, timeout=10).stdout.strip()
    except (subprocess.SubprocessError, OSError) as exc:
        return f"error:{exc}"


def _http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _escalate(unit: str, detail: str, *, dry_run: bool) -> dict:
    """Ask a headless Claude agent to review and resolve a stuck unit."""
    claude = shutil.which("claude")
    if not claude:
        return {"unit": unit, "ok": False, "error": "claude CLI not found"}
    prompt = (
        f"TwakAI service watchdog escalation.\n"
        f"The systemd user unit '{unit}' is still failing after "
        f"{ESCALATE_AFTER} automatic restart attempts.\n"
        f"Detail: {detail}\n\n"
        f"Investigate the root cause using `journalctl --user -u {unit}` and the "
        f"repo at {REPO_ROOT}. If you can safely fix it (config, dependency, or a "
        f"code bug), do so and restart the unit. Then reply with a one-paragraph "
        f"summary of the cause and the fix you applied. If it needs human input, "
        f"say exactly what is required. Do not perform any on-chain / signing "
        f"actions."
    )
    if dry_run:
        return {"unit": unit, "ok": True, "dry_run": True, "summary": "(escalation skipped: dry-run)"}
    try:
        proc = subprocess.run(
            [claude, "-p", prompt, "--permission-mode", "acceptEdits"],
            capture_output=True, text=True, timeout=600, cwd=str(REPO_ROOT),
        )
        summary = (proc.stdout or proc.stderr or "").strip()
        return {"unit": unit, "ok": proc.returncode == 0, "summary": summary[:2000]}
    except subprocess.SubprocessError as exc:
        return {"unit": unit, "ok": False, "error": str(exc)}


# Per-timeframe staleness threshold (seconds). A pair is "stale" when its newest
# candle is older than this — i.e. the live feed has stopped updating it.
FRESHNESS_THRESHOLD = {"5m": 600, "15m": 1800, "1h": 7200, "4h": 21600, "1d": 100000, "1w": 700000}
_MS_DB = REPO_ROOT / "user_data" / "agent" / "market_structure.sqlite"


def _check_data_freshness() -> dict:
    """Verify the live candle feed is current for every enabled (pair, timeframe).

    Reads the WS-ingested market_structure DB directly (cheap) — this is the
    source of truth for active trading now that confluence/router read sqlite,
    not freqtrade feathers. Flags any pair whose newest candle has gone stale.
    """
    import os
    # Use the same store the app uses: postgres when MARKET_DB_URL is set
    # (full cutover), sqlite otherwise. open_db() honors MARKET_DB_URL.
    if not os.environ.get("MARKET_DB_URL") and not _MS_DB.exists():
        return {"available": False, "reason": "no market_structure db"}
    now = int(time.time())
    stale: list[dict] = []
    checked = 0
    worst = 0
    try:
        from event_pipeline.market_structure.schema import open_db
        con = open_db(_MS_DB, timeout=5)
        try:
            rows = con.execute(
                "SELECT pair, timeframe FROM market_watch_config WHERE enabled=1"
            ).fetchall()
            for r in rows:
                pair, tf = r["pair"], r["timeframe"]
                thr = FRESHNESS_THRESHOLD.get(tf, 3600)
                got = con.execute(
                    "SELECT MAX(ts) AS m FROM candles WHERE pair=? AND timeframe=?",
                    (pair, tf),
                ).fetchone()
                last = int(got["m"]) if got and got["m"] else None
                checked += 1
                age = (now - last) if last else None
                if age is None or age > thr:
                    stale.append({"pair": pair, "timeframe": tf,
                                  "age_s": age, "threshold_s": thr})
                if age:
                    worst = max(worst, age)
        finally:
            con.close()
    except Exception as exc:
        return {"available": False, "reason": str(exc)}

    # Group stale pairs for a compact alert.
    stale_pairs = sorted({s["pair"] for s in stale})
    return {
        "available": True,
        "checked": checked,
        "stale_count": len(stale),
        "stale_pairs": stale_pairs,
        "stale_detail": stale[:40],
        "worst_age_s": worst,
        "all_fresh": len(stale) == 0,
    }


def _check_claude_auth(dry_run: bool) -> dict:
    """Proactively refresh the Claude OAuth token before it expires; report status."""
    try:
        from control_plane.claude_auth import ensure_fresh, read_token
    except Exception as exc:  # import guard — never let this break the watchdog
        return {"status": "unknown", "detail": f"import failed: {exc}"}
    if dry_run:
        tok = read_token()
        return {"status": "dry_run", "token": tok, "detail": "skipped refresh (dry-run)"}
    try:
        return ensure_fresh()
    except Exception as exc:
        return {"status": "unknown", "detail": f"check failed: {exc}"}


def run_once(*, dry_run: bool = False, escalate: bool = True) -> dict:
    state = _read_json(STATE_PATH)
    fail_counts: dict = state.get("fail_counts", {})
    last_escalation: dict = state.get("last_escalation", {})
    now = time.time()

    services: list[dict] = []
    alerts: list[dict] = []
    actions: list[dict] = []
    escalations: list[dict] = []

    # Map http probe results onto their owning unit.
    http_unhealthy: dict[str, str] = {}
    for probe in HTTP_PROBES:
        if not _http_ok(probe["url"]):
            http_unhealthy[probe["owner"]] = probe["label"]

    for spec in EXPECTED:
        unit = spec["unit"]
        active = _is_active(unit)
        http_label = http_unhealthy.get(unit)
        healthy = (active == "active") and (http_label is None)
        reason = ""
        if active != "active":
            reason = f"systemd state '{active}'"
        elif http_label:
            reason = f"{http_label} HTTP probe failing"

        restarted = False
        if not healthy:
            count = int(fail_counts.get(unit, 0)) + 1
            fail_counts[unit] = count
            alerts.append({
                "unit": unit, "severity": "critical" if spec["critical"] else "warning",
                "reason": reason, "consecutive_failures": count,
            })
            # Auto-restart unless we've given up (crash-loop guard).
            if count <= RESTART_GIVE_UP:
                if dry_run:
                    actions.append({"unit": unit, "action": "would_restart", "reason": reason})
                else:
                    res = _systemctl("restart", unit, timeout=120)
                    actions.append({
                        "unit": unit, "action": "restart",
                        "rc": res.returncode, "reason": reason,
                        "stderr": (res.stderr or "").strip()[:500],
                    })
                    restarted = res.returncode == 0
            else:
                actions.append({"unit": unit, "action": "gave_up",
                                "reason": f"{count} consecutive failures"})

            # Escalate to an agent on repeated failure (cooldown-gated).
            if escalate and count >= ESCALATE_AFTER:
                last = float(last_escalation.get(unit, 0))
                if now - last >= ESCALATE_COOLDOWN:
                    esc = _escalate(unit, reason, dry_run=dry_run)
                    esc["at"] = int(now)
                    escalations.append(esc)
                    last_escalation[unit] = now
                    alerts[-1]["escalated"] = True
        else:
            fail_counts[unit] = 0

        has_probe = any(p["owner"] == unit for p in HTTP_PROBES)
        http_probe = None
        if has_probe:
            http_probe = "failing" if http_label else "ok"
        services.append({
            "unit": unit,
            "kind": spec["kind"],
            "critical": spec["critical"],
            "active": active,
            "http_probe": http_probe,
            "healthy": healthy,
            "consecutive_failures": int(fail_counts.get(unit, 0)),
            "restarted": restarted,
        })

    # Verify the live candle feed is current for every enabled pair.
    data_freshness = _check_data_freshness()
    if data_freshness.get("available") and not data_freshness.get("all_fresh"):
        pairs = data_freshness.get("stale_pairs", [])
        alerts.append({
            "unit": "data-feed",
            "severity": "critical" if len(pairs) >= 3 else "warning",
            "reason": f"{data_freshness['stale_count']} stale feed(s): {', '.join(pairs[:8])}"
                      + (" …" if len(pairs) > 8 else ""),
        })

    # Keep the Claude OAuth session alive so the AI router never silently falls
    # back to rule-based because the access token quietly expired.
    claude_auth = _check_claude_auth(dry_run)
    if claude_auth.get("status") == "login_required":
        alerts.append({
            "unit": "claude-oauth", "severity": "critical",
            "reason": claude_auth.get("detail", "Claude AI re-login required"),
        })
    elif claude_auth.get("status") == "unavailable":
        alerts.append({
            "unit": "claude-oauth", "severity": "warning",
            "reason": claude_auth.get("detail", "Claude AI unavailable"),
        })

    snapshot = {
        "available": True,
        "checked_at": int(now),
        "checked_at_iso": datetime.now(timezone.utc).isoformat(),
        "all_healthy": all(s["healthy"] for s in services)
                       and claude_auth.get("status") not in {"login_required", "unavailable"}
                       and (data_freshness.get("all_fresh", True) if data_freshness.get("available") else True),
        "services": services,
        "claude_auth": claude_auth,
        "data_freshness": data_freshness,
        "alerts": alerts,
        "actions": actions,
        "escalations": escalations,
        "dry_run": dry_run,
    }

    if not dry_run:
        _write_json(HEALTH_PATH, snapshot)
        _write_json(STATE_PATH, {
            "fail_counts": fail_counts,
            "last_escalation": last_escalation,
            "updated_at": int(now),
        })
    return snapshot


def main() -> int:
    parser = argparse.ArgumentParser(description="TwakAI service watchdog / self-heal worker.")
    parser.add_argument("--dry-run", action="store_true", help="report only; do not restart or escalate")
    parser.add_argument("--no-escalate", action="store_true", help="auto-restart but never call the agent")
    args = parser.parse_args()
    snap = run_once(dry_run=args.dry_run, escalate=not args.no_escalate)
    status = "OK" if snap["all_healthy"] else "DEGRADED"
    ca = snap.get("claude_auth", {})
    df = snap.get("data_freshness", {})
    feed = (f"feed:{df['checked']-df['stale_count']}/{df['checked']}fresh"
            if df.get("available") else "feed:n/a")
    print(f"watchdog: {status} — "
          f"{sum(1 for s in snap['services'] if s['healthy'])}/{len(snap['services'])} healthy, "
          f"claude:{ca.get('status', '?')}, {feed}, "
          f"{len(snap['actions'])} actions, {len(snap['escalations'])} escalations", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
