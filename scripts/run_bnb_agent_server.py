#!/usr/bin/env python3
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from typing import Any
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.competition_loop import build_competition_loop
from event_pipeline.providers.bnb_agent_sdk import (
    BnbAgentSdkProvider,
    normalize_news_items,
)


class BnbAgentNewsSearcher:
    def search(self, query: str, max_results: int = 10) -> list[dict[str, str]]:
        if not query.strip():
            raise ValueError("query is required")
        max_results = max(1, min(int(max_results), 25))
        try:
            from ddgs import DDGS
        except ImportError as exc:
            raise RuntimeError("ddgs package is not installed") from exc

        ddgs = DDGS()
        rows = list(ddgs.news(query, max_results=max_results))
        if not rows:
            rows = list(ddgs.text(query, max_results=max_results))
        return [item.to_dict() for item in normalize_news_items(rows, limit=max_results)]


class BnbAgentHandler(BaseHTTPRequestHandler):
    provider = BnbAgentSdkProvider()
    searcher = BnbAgentNewsSearcher()
    agent_url = "http://127.0.0.1:8003"
    mcp_url: str | None = None
    root = REPO_ROOT

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/health":
            self._json_response(200, self.provider.build_server_status(
                agent_url=self.agent_url,
                mcp_url=self.mcp_url,
            ))
            return
        if path == "/profile":
            self._json_response(200, self.provider.build_profile(
                agent_url=self.agent_url,
                mcp_url=self.mcp_url,
            ).to_dict())
            return
        if path in {"/loop", "/decision-passport"}:
            self._json_response(200, build_competition_loop(self.root))
            return
        if path == "/erc8183/health":
            self._json_response(
                200,
                {
                    "status": "disabled",
                    "reason": "erc8183 paid-job server is intentionally not enabled in read-only mode",
                },
            )
            return
        self._json_response(404, {"error": "not_found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
            if path == "/search":
                query = str(body.get("query", "")).strip()
                max_results = int(body.get("max_results", 10))
                results = self.searcher.search(query, max_results=max_results)
                self._json_response(
                    200,
                    {
                        "success": True,
                        "query": query,
                        "results_count": len(results),
                        "results": results,
                        "boundary": "direct_read_only",
                    },
                )
                return
            self._json_response(404, {"error": "not_found"})
        except ValueError as error:
            self._json_response(400, {"success": False, "error": str(error)})
        except RuntimeError as error:
            self._json_response(503, {"success": False, "error": str(error)})

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        if length > 128 * 1024:
            raise ValueError("request body exceeds 128 KiB")
        return json.loads(self.rfile.read(length))

    def _json_response(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        print(f"bnb-agent-server: {format % args}", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the TwakAI BNB Agent read-only signal server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8003)
    parser.add_argument("--agent-url", default="http://127.0.0.1:8003")
    parser.add_argument("--mcp-url", default=None)
    parser.add_argument("--root", default=str(REPO_ROOT))
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    BnbAgentHandler.agent_url = args.agent_url.rstrip("/")
    BnbAgentHandler.mcp_url = args.mcp_url.rstrip("/") if args.mcp_url else None
    BnbAgentHandler.root = Path(args.root).resolve()
    server = ThreadingHTTPServer((args.host, args.port), BnbAgentHandler)
    print(f"TwakAI BNB agent server: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
