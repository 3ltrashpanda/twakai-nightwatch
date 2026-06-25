#!/usr/bin/env python3
from __future__ import annotations

import argparse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from control_plane.service import ControlPlane
from control_plane.lab_service import TradingLab
from control_plane.agent_service import CodexAgent


class DashboardHandler(SimpleHTTPRequestHandler):
    control_plane = ControlPlane(REPO_ROOT)
    trading_lab = TradingLab(REPO_ROOT, control_plane=control_plane)
    agent = CodexAgent(REPO_ROOT, control_plane, trading_lab)
    static_dir = REPO_ROOT / "web"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(self.static_dir), **kwargs)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/state":
            self._json_response(200, self.control_plane.dashboard_state())
            return
        if path == "/api/lab":
            self._json_response(200, self.trading_lab.state())
            return
        if path == "/api/agent/status":
            self._json_response(200, self.agent.status())
            return
        if path == "/api/agent/history":
            self._json_response(200, {"history": self.agent.history()})
            return
        if path == "/api/stacks/metrics":
            self._json_response(200, self.trading_lab.stack_metrics())
            return
        if path == "/api/paper-trading/skipped":
            self._json_response(200, {"skipped": self.trading_lab.skipped_trades()})
            return
        if path == "/api/paper-trading/attribution":
            from urllib.parse import parse_qs, urlparse as _up
            qs = parse_qs(_up(self.path).query)
            pair = qs.get("pair", [None])[0]
            limit = int(qs.get("limit", ["200"])[0])
            self._json_response(200, self.trading_lab.paper_attribution(pair=pair, limit=limit))
            return
        if path == "/api/backtests/runs":
            self._json_response(200, {"runs": self.trading_lab.backtest_runs()})
            return
        if path == "/api/market-watch/config":
            self._json_response(200, {"pairs": self.trading_lab.market_watch_config()})
            return
        if path == "/api/portfolio/status":
            self._json_response(200, self.trading_lab.portfolio_status())
            return
        if path == "/api/portfolio/snapshots":
            from urllib.parse import parse_qs, urlparse as _up
            qs = parse_qs(_up(self.path).query)
            limit = int(qs.get("limit", ["24"])[0])
            self._json_response(200, {"snapshots": self.trading_lab.portfolio_snapshots(limit=limit)})
            return
        if path == "/api/portfolio/settled-trades":
            self._json_response(200, {"trades": self.trading_lab._portfolio_controller().settled_trades()})
            return
        if path == "/api/control/status":
            # Lightweight gate-status — does NOT load full state
            cp = self.control_plane
            try:
                s = cp.load_state()
                self._json_response(200, {
                    "emergency_stop":            s.emergency_stop,
                    "live_execution_authorized": s.live_execution_authorized,
                    "autonomy_level":            s.autonomy_level,
                    "wallet_address":            getattr(s, "wallet_address", ""),
                    "chain":                     getattr(s, "chain", "bsc"),
                    "execution_provider":        getattr(s, "execution_provider", "twak"),
                    "risk":                      getattr(s, "risk_policy", {}),
                })
            except Exception as exc:
                self._json_response(200, {"error": str(exc), "emergency_stop": True, "live_execution_authorized": False})
            return
        if path == "/api/twak/wallet":
            self._json_response(200, self.trading_lab.twak_wallet_status())
            return
        if path == "/api/twak/balance":
            from urllib.parse import parse_qs, urlparse as _up
            qs = parse_qs(_up(self.path).query)
            chain = qs.get("chain", ["bsc"])[0]
            self._json_response(200, self.trading_lab.twak_wallet_balance(chain))
            return
        if path == "/api/twak/compete":
            self._json_response(200, self.trading_lab.twak_compete_status())
            return
        if path == "/api/competition/registration":
            self._json_response(200, self.trading_lab.competition_registration())
            return
        if path == "/api/service-health":
            self._json_response(200, self.trading_lab.service_health())
            return
        if path == "/api/wallet/portfolio":
            self._json_response(200, self.trading_lab.wallet_portfolio())
            return
        if path == "/api/wallet/dust":
            self._json_response(200, {"dust": self.trading_lab.dust_tokens()})
            return
        if path == "/api/workers/status":
            self._json_response(200, self.trading_lab.token_worker_status())
            return
        if path == "/api/allocation/status":
            self._json_response(200, self.trading_lab.allocation_manager_status())
            return
        if path.startswith("/api/passports"):
            from urllib.parse import parse_qs, urlparse as _up
            parts2 = path.strip("/").split("/")
            if len(parts2) == 3 and parts2[2]:
                try:
                    self._json_response(200, self.trading_lab.get_decision_passport(parts2[2]))
                except ValueError as err:
                    self._json_response(404, {"error": str(err)})
                return
            qs = parse_qs(_up(self.path).query)
            limit = int(qs.get("limit", ["50"])[0])
            mode = qs.get("mode", [None])[0]
            pair = qs.get("pair", [None])[0]
            route_action = qs.get("route_action", [None])[0]
            self._json_response(200, self.trading_lab.list_decision_passports(
                limit=limit, mode=mode, pair=pair, route_action=route_action
            ))
            return
        if path == "/api/restraints":
            from urllib.parse import parse_qs, urlparse as _up
            qs = parse_qs(_up(self.path).query)
            limit = int(qs.get("limit", ["100"])[0])
            pair = qs.get("pair", [None])[0]
            self._json_response(200, self.trading_lab.list_restraints(limit=limit, pair=pair))
            return
        if path == "/api/x402/journal":
            self._json_response(200, self.trading_lab.x402_journal())
            return
        if path == "/api/x402/intel-endpoints":
            cfg = self.trading_lab._live_auto_signal_config()
            endpoints = cfg.get("x402_intel_endpoints") or []
            daily_cap = float(cfg.get("x402_intel_daily_cap_usd", 0.50))
            gate = self.trading_lab._x402_gate()
            daily_spent = sum(
                float(r.get("quoted_cost_usd", 0))
                for r in gate.today_purchases()
                if r.get("approved") and r.get("provider", "").startswith("x402_intel")
            )
            self._json_response(200, {
                "endpoints": endpoints,
                "daily_cap_usd": daily_cap,
                "daily_spent_usd": round(daily_spent, 4),
                "daily_remaining_usd": round(max(0.0, daily_cap - daily_spent), 4),
            })
            return
        if path == "/api/ingest/status":
            self._json_response(200, self.trading_lab.ingest_status())
            return
        if path == "/api/coverage":
            try:
                self._json_response(200, self.trading_lab.coverage())
            except Exception as exc:
                self._json_response(500, {"error": str(exc)})
            return
        if path == "/api/key-levels":
            try:
                import json as _json
                kl_path = self.trading_lab.root / "user_data/signals/key_levels.json"
                payload = _json.loads(kl_path.read_text(encoding="utf-8")) if kl_path.exists() else {}
                self._json_response(200, payload)
            except Exception as exc:
                self._json_response(500, {"error": str(exc)})
            return
        if path == "/api/stacks/dashboard":
            self._json_response(200, self.trading_lab.stacks_dashboard())
            return
        if path == "/api/scanner/volume":
            # Latest CMC volume/velocity scanner output (written by the scanner timer).
            import json as _json
            p = REPO_ROOT / "user_data" / "signals" / "cmc_volume_scanner.json"
            try:
                self._json_response(200, _json.loads(p.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                self._json_response(200, {"generated_at": 0, "top": [], "scanned": 0})
            return
        if path == "/api/maintenance/status":
            self._json_response(200, self.trading_lab.db_maintenance_status())
            return
        if path == "/api/confluence":
            from urllib.parse import parse_qs, urlparse as _up
            qs = parse_qs(_up(self.path).query)
            pair = qs.get("pair", [None])[0]
            if not pair:
                self._json_response(400, {"error": "pair required"})
                return
            self._json_response(200, self.trading_lab.confluence(pair=pair))
            return
        if path == "/api/fingerprints/detail":
            from urllib.parse import parse_qs, urlparse as _up
            qs = parse_qs(_up(self.path).query)
            pair = qs.get("pair", [None])[0]
            if not pair:
                self._json_response(400, {"error": "pair required"})
                return
            self._json_response(200, self.trading_lab.fingerprint_detail(pair=pair))
            return
        if path.startswith("/api/fingerprints"):
            from urllib.parse import parse_qs, urlparse as _up
            qs = parse_qs(_up(self.path).query)
            pair = qs.get("pair", [None])[0]
            timeframe = qs.get("timeframe", [None])[0]
            level_type = qs.get("level_type", [None])[0]
            min_samples = int(qs.get("min_samples", ["0"])[0])
            has_edge = qs.get("has_edge", [""])[0].lower() in {"1", "true"}
            result = self.trading_lab.fingerprints(
                pair=pair,
                timeframe=timeframe,
                level_type=level_type,
                min_samples=min_samples,
                has_edge=has_edge,
            )
            self._json_response(200, {"fingerprints": result})
            return
        if path == "/api/level-activity":
            from urllib.parse import parse_qs, urlparse as _up
            qs = parse_qs(_up(self.path).query)
            pair = qs.get("pair", [None])[0]
            limit = int(qs.get("limit", ["50"])[0])
            result = self.trading_lab.recent_level_touches(pair=pair, limit=limit)
            self._json_response(200, {"touches": result})
            return
        if path == "/api/live-trading/state":
            self._json_response(200, self.trading_lab.live_state())
            return
        if path == "/api/live-trading/auto-signal":
            self._json_response(200, self.trading_lab._live_auto_signal_config())
            return
        if path == "/api/paper-trading/auto-signal":
            self._json_response(200, self.trading_lab._paper_auto_signal_config())
            return
        if path == "/api/paper-trading/positions":
            self._json_response(200, {"positions": self.trading_lab._paper_positions()})
            return
        if path == "/api/paper-trading/signal-feed":
            from urllib.parse import parse_qs, urlparse as _up
            qs = parse_qs(_up(self.path).query)
            limit = int(qs.get("limit", ["80"])[0])
            self._json_response(200, {"signals": self.trading_lab.signal_feed(limit=limit)})
            return
        parts = path.strip("/").split("/")
        if (
            len(parts) == 5
            and parts[:3] == ["api", "backtests", "jobs"]
            and parts[4] == "log"
        ):
            try:
                payload = self.trading_lab.backtest_log(parts[3])
                self._json_response(200, payload)
            except ValueError as error:
                self._json_response(400, {"error": str(error)})
            return
        if len(parts) in {3, 4} and parts[:2] == ["api", "skills"]:
            skill_id = parts[2]
            if len(parts) == 4 and parts[3] != "manifest":
                self._json_response(404, {"error": "not_found"})
                return
            payload = self.trading_lab.skill_manifest(skill_id) if len(
                parts
            ) == 4 else self.trading_lab.skill_detail(skill_id)
            self._json_response(200, payload)
            return
        super().do_GET()

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
            if path == "/api/autonomy":
                state = self.control_plane.set_autonomy(str(body.get("level", "")))
                self._json_response(200, state.to_dict())
                return
            if path == "/api/emergency-stop":
                state = self.control_plane.set_emergency_stop(bool(body.get("active", True)))
                self._json_response(200, state.to_dict())
                return
            if path == "/api/live-authorization":
                state = self.control_plane.set_live_execution_authorized(
                    bool(body.get("authorized", False))
                )
                self._json_response(200, state.to_dict())
                return
            if path == "/api/risk":
                # Unified risk panel: control_state.risk is the policy of record, but
                # several execution-facing fields are consumed by the auto-signal loop
                # from live_auto_signal.json (max_open_auto, min_confidence, notional,
                # composite gate, trailing). Mirror those so ONE panel drives the router.
                body = dict(body or {})
                exec_cfg: dict = {}
                # Mirror true risk fields that the live loop reads under different names.
                if "max_open_positions" in body:
                    exec_cfg["max_open_auto"] = int(body["max_open_positions"])
                if "minimum_confidence" in body:
                    exec_cfg["min_confidence"] = float(body["minimum_confidence"])
                # Execution-only fields: route to live_auto_signal, strip from risk body
                # (set_risk_policy rejects unknown keys).
                for _k in ("notional_usd", "min_composite_score", "trail_after_profit_pct"):
                    if _k in body:
                        exec_cfg[_k] = body.pop(_k)
                state = (
                    self.control_plane.set_risk_policy(body)
                    if body
                    else self.control_plane.load_state()
                )
                if exec_cfg:
                    try:
                        self.trading_lab.set_live_auto_signal(exec_cfg)
                    except (ValueError, OSError) as _exc:
                        self._json_response(400, {"error": f"exec policy: {_exc}"})
                        return
                self._json_response(200, state.to_dict())
                return
            if path in ("/api/heartbeat", "/api/twak/heartbeat"):
                # sign=False by default — sign-message requires an interactive OS
                # keychain session that is not available in the daemon context.
                try:
                    proof = self.control_plane.create_heartbeat(
                        sign=bool(body.get("sign", False))
                    )
                    self._json_response(200, proof.to_dict())
                except Exception as _hb_exc:
                    self._json_response(500, {"error": str(_hb_exc)})
                return
            if path == "/api/x402/quote":
                quote = self.control_plane.quote_x402(str(body.get("url", "")))
                self._json_response(200, quote)
                return
            if path == "/api/x402/intel-quote":
                url = str(body.get("url", ""))
                symbol = str(body.get("symbol", "BTC")).upper()
                url_resolved = url.format(symbol=symbol, pair=f"{symbol}/USDT")
                quote = self.trading_lab._x402_quote_intel(url_resolved)
                self._json_response(200, {"url": url_resolved, "quote": quote})
                return
            if path == "/api/skills/add":
                skill = self.trading_lab.add_skill(body)
                self._json_response(200, skill)
                return
            if path == "/api/skills/toggle":
                skill = self.trading_lab.set_skill_enabled(
                    str(body.get("skill_id", "")),
                    bool(body.get("enabled", False)),
                )
                self._json_response(200, skill)
                return
            if path == "/api/skills/import":
                skill = self.trading_lab.import_skill_url(str(body.get("url", "")))
                self._json_response(200, skill)
                return
            if path == "/api/strategy-controls/update":
                result = self.trading_lab.update_strategy_controls(body)
                self._json_response(200, result)
                return
            if path == "/api/strategy-controls/reset":
                result = self.trading_lab.reset_strategy_controls(
                    str(body.get("strategy", ""))
                )
                self._json_response(200, result)
                return
            if path == "/api/stacks/upsert":
                result = self.trading_lab.upsert_stack(body)
                self._json_response(200, result)
                return
            if path == "/api/stacks/add-strategy":
                result = self.trading_lab.add_strategy_to_stack(body)
                self._json_response(200, result)
                return
            if path == "/api/stacks/delete":
                result = self.trading_lab.delete_stack(str(body.get("stack_id", "")))
                self._json_response(200, result)
                return
            if path == "/api/stacks/evaluate":
                result = self.trading_lab.run_stack_evaluator()
                self._json_response(200, result)
                return
            if path == "/api/agent/chat":
                response = self.agent.chat(str(body.get("message", "")))
                self._json_response(200, response)
                return
            if path == "/api/backtests":
                job = self.trading_lab.start_backtest(body)
                self._json_response(202, job)
                return
            if path == "/api/backtests/delete":
                result = self.trading_lab.delete_backtest(
                    str(body.get("kind", "")),
                    str(body.get("record_id", "")),
                )
                self._json_response(200, result)
                return
            if path == "/api/backtests/cancel":
                result = self.trading_lab.cancel_backtest(
                    str(body.get("job_id", "")),
                )
                self._json_response(200, result)
                return
            if path == "/api/paper-trading/toggle":
                result = self.trading_lab.set_paper_enabled(
                    bool(body.get("enabled", False)),
                )
                self._json_response(200, result)
                return
            if path == "/api/paper-trading/kill-switch":
                result = self.trading_lab.set_paper_kill_switch(
                    bool(body.get("active", True)),
                )
                self._json_response(200, result)
                return
            if path == "/api/paper-trading/open":
                result = self.trading_lab.open_paper_position(body)
                self._json_response(200, result)
                return
            if path == "/api/paper-trading/mark":
                result = self.trading_lab.mark_paper_position(
                    str(body.get("position_id", "")),
                    float(body.get("mark_price", 0.0)),
                )
                self._json_response(200, result)
                return
            if path == "/api/paper-trading/monitor/start":
                result = self.trading_lab.start_paper_monitor(
                    str(body.get("position_id", "")),
                )
                self._json_response(200, result)
                return
            if path == "/api/paper-trading/monitor/stop":
                result = self.trading_lab.stop_paper_monitor(
                    str(body.get("position_id", "")),
                )
                self._json_response(200, result)
                return
            if path == "/api/paper-trading/remove":
                result = self.trading_lab.remove_paper_position(
                    str(body.get("position_id", "")),
                    str(body.get("reason", "manual_remove")),
                )
                self._json_response(200, result)
                return
            if path == "/api/paper-trading/clear":
                result = self.trading_lab.clear_paper_positions()
                self._json_response(200, result)
                return
            if path == "/api/router-policy/update":
                result = self.trading_lab.update_router_policy(body)
                self._json_response(200, result)
                return
            if path == "/api/router-policy/auto":
                result = self.trading_lab.run_auto_router_policy(
                    apply=bool(body.get("apply", False)),
                )
                self._json_response(200, result)
                return
            if path == "/api/skill-flow/update":
                result = self.trading_lab.update_skill_flow(body)
                self._json_response(200, result)
                return
            if path == "/api/paper-trading/skip":
                result = self.trading_lab.record_skipped_trade(body)
                self._json_response(200, result)
                return
            if path == "/api/stacks/duplicate":
                src = str(body.get("stack_id", ""))
                name = str(body.get("name", ""))
                result = self.trading_lab.duplicate_stack(src, name)
                self._json_response(200, result)
                return
            if path == "/api/stacks/toggle":
                result = self.trading_lab.toggle_stack(
                    str(body.get("stack_id", "")),
                    bool(body.get("enabled", False)),
                )
                self._json_response(200, result)
                return
            if path == "/api/backtests/runs/store":
                result = self.trading_lab.store_backtest_run(body)
                self._json_response(200, result)
                return
            if path == "/api/market-watch/set":
                result = self.trading_lab.set_market_watch(
                    str(body.get("pair", "")),
                    str(body.get("timeframe", "")),
                    bool(body.get("enabled", True)),
                )
                self._json_response(200, result)
                return
            if path == "/api/passports/create":
                result = self.trading_lab.create_decision_passport(body)
                self._json_response(200, result)
                return
            if path == "/api/passports/update":
                decision_id = str(body.pop("decision_id", ""))
                result = self.trading_lab.update_decision_passport(decision_id, body)
                self._json_response(200, result)
                return
            if path == "/api/restraints/record":
                result = self.trading_lab.record_restraint(body)
                self._json_response(200, result)
                return
            if path == "/api/portfolio/snapshot":
                result = self.trading_lab.portfolio_snapshot()
                self._json_response(200, result)
                return
            if path == "/api/portfolio/record-trade":
                result = self.trading_lab.record_settled_trade(body)
                self._json_response(200, result)
                return
            if path == "/api/wallet/export-mnemonic":
                result = self.trading_lab.export_mnemonic(body)
                self._json_response(200, result)
                return
            if path == "/api/wallet/hold-mode":
                result = self.trading_lab.set_paper_auto_signal(
                    {"defensive_hold": bool(body.get("enabled", False))}
                )
                self._json_response(200, result)
                return
            if path == "/api/allocation/dry-run":
                result = self.trading_lab.set_allocation_dry_run(bool(body.get("enabled", True)))
                self._json_response(200, result)
                return
            if path == "/api/twak/compete/register":
                result = self.trading_lab.twak_compete_register()
                self._json_response(200, result)
                return
            if path == "/api/twak/quote":
                result = self.trading_lab.twak_swap_quote(body)
                self._json_response(200, result)
                return
            if path == "/api/twak/preview":
                result = self.trading_lab.twak_swap_preview(body)
                self._json_response(200, result)
                return
            if path == "/api/bsc/verify":
                result = self.trading_lab.bsc_verify(body)
                self._json_response(200, result)
                return
            if path == "/api/x402/voi-check":
                result = self.trading_lab.x402_voi_check(body)
                self._json_response(200, result)
                return
            if path == "/api/paper-trading/auto-signal":
                result = self.trading_lab.set_paper_auto_signal(body)
                self._json_response(200, result)
                return
            # ---- Live trading routes (real money) ----
            if path == "/api/live-trading/open":
                result = self.trading_lab.open_live_position(body)
                self._json_response(200, result)
                return
            if path == "/api/live-trading/close":
                result = self.trading_lab.close_live_position(
                    str(body.get("position_id", "")),
                    float(body.get("close_price", 0.0)),
                    str(body.get("reason", "manual")),
                )
                self._json_response(200, result)
                return
            if path == "/api/live-trading/mark":
                result = self.trading_lab.mark_live_position(
                    str(body.get("position_id", "")),
                    float(body.get("mark_price", 0.0)),
                )
                self._json_response(200, result)
                return
            if path == "/api/live-trading/auto-signal":
                result = self.trading_lab.set_live_auto_signal(body)
                self._json_response(200, result)
                return
            if path == "/api/scan/key-levels":
                result = self.trading_lab.scan_key_levels()
                self._json_response(200, result)
                return
            if path == "/api/ai-route":
                from control_plane.ai_router import route as ai_route, build_state_from_feather
                from pathlib import Path as _P
                pair = str(body.get("pair", "BTC/USDT"))
                data_dir = self.trading_lab.root / "user_data/data/binanceus"
                kl_path = self.trading_lab.root / "user_data/signals/key_levels.json"
                state = build_state_from_feather(pair, data_dir, kl_path)
                decision = ai_route(state)
                self._json_response(200, decision.to_dict())
                return
            if path == "/api/router-backtest":
                from event_pipeline.router_backtest import run_router_backtest
                from pathlib import Path as _P
                pair = str(body.get("pair", "BTC/USDT"))
                use_ai = bool(body.get("use_ai", True))
                data_dir = self.trading_lab.root / "user_data/data/binanceus"
                kl_path = self.trading_lab.root / "user_data/signals/key_levels.json"
                result_obj = run_router_backtest(pair, data_dir, kl_path, use_ai=use_ai)
                d = result_obj.to_dict()
                d["trades"] = d["trades"][:50]  # cap for response size
                self._json_response(200, d)
                return
            if path == "/api/maintenance/run":
                dry_run = bool(body.get("dry_run", False))
                result = self.trading_lab.run_db_maintenance(dry_run=dry_run)
                self._json_response(200, result)
                return
            self._json_response(404, {"error": "not_found"})
        except (ValueError, RuntimeError, json.JSONDecodeError) as error:
            self._json_response(400, {"error": str(error)})

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        if length > 128 * 1024:
            raise ValueError("request body exceeds 128 KiB")
        return json.loads(self.rfile.read(length))

    def _json_response(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        print(f"dashboard: {format % args}", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the TwakAI control dashboard.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    server = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    print(f"TwakAI dashboard: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
