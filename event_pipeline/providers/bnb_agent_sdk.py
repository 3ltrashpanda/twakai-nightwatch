from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
from importlib.util import find_spec
from typing import Any


@dataclass(frozen=True)
class BnbAgentProfile:
    name: str
    description: str
    network: str
    endpoints: tuple[dict[str, str], ...]
    execution_provider: str = "twak"
    signing_provider: str = "twak_local_keystore"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class BnbNewsItem:
    title: str
    body: str
    url: str
    date: str = ""
    source: str = ""

    @classmethod
    def from_raw(cls, row: dict[str, Any]) -> BnbNewsItem:
        return cls(
            title=str(row.get("title") or "").strip(),
            body=str(row.get("body") or row.get("snippet") or row.get("description") or "").strip(),
            url=str(row.get("url") or row.get("href") or "").strip(),
            date=str(row.get("date") or row.get("published") or "").strip(),
            source=str(row.get("source") or row.get("publisher") or row.get("provider") or "").strip(),
        )

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


class BnbAgentSdkProvider:
    """Identity/discovery boundary; transaction signing remains in TWAK."""

    package_name = "bnbagent"

    def is_available(self) -> bool:
        return find_spec(self.package_name) is not None

    def build_profile(
        self,
        *,
        agent_url: str,
        mcp_url: str | None = None,
    ) -> BnbAgentProfile:
        endpoints = [
            {
                "name": "Trading Agent",
                "endpoint": agent_url,
                "version": "0.1.0",
                "capabilities": "health,profile,search,loop,decision-passport",
            }
        ]
        if mcp_url:
            endpoints.append(
                {
                    "name": "MCP",
                    "endpoint": mcp_url,
                    "version": "2025-03-26",
                }
            )
        return BnbAgentProfile(
            name="TwakAI",
            description=(
                "A self-custodial BSC agent team using CMC intelligence, "
                "regime-aware price-action fingerprints, centralized risk rules, "
                "and Trust Wallet Agent Kit as its sole execution layer."
            ),
            network="bsc",
            endpoints=tuple(endpoints),
        )

    def dependency_status(self) -> dict[str, bool]:
        return {
            "bnbagent": self.is_available(),
            "ddgs": find_spec("ddgs") is not None,
        }

    def build_server_status(
        self,
        *,
        agent_url: str,
        mcp_url: str | None = None,
    ) -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "twakai-bnb-agent-server",
            "mode": "direct_read_only",
            "network": "bsc",
            "profile": self.build_profile(agent_url=agent_url, mcp_url=mcp_url).to_dict(),
            "dependencies": self.dependency_status(),
            "execution_provider": "twak",
            "signing_provider": "twak_local_keystore",
            "capabilities": [
                "direct_news_search",
                "competition_loop_snapshot",
                "decision_passport_preview",
                "read_only_health_profile",
            ],
            "safety": {
                "signs_transactions": False,
                "requires_private_key": False,
                "paper_or_preview_until_authorized": True,
            },
        }


def normalize_news_items(rows: list[dict[str, Any]], limit: int = 10) -> list[BnbNewsItem]:
    seen: set[str] = set()
    items: list[BnbNewsItem] = []
    for row in rows:
        item = BnbNewsItem.from_raw(row)
        if not item.title and not item.body:
            continue
        dedupe_key = item.url or hashlib.sha1(
            f"{item.title}|{item.body}".encode("utf-8")
        ).hexdigest()
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        items.append(item)
        if len(items) >= limit:
            break
    return items
