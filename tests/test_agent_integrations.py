from __future__ import annotations

import unittest

from event_pipeline.providers.bnb_agent_sdk import BnbAgentSdkProvider, normalize_news_items


class AgentIntegrationTests(unittest.TestCase):
    def test_bnb_agent_profile_keeps_twak_as_signer(self):
        profile = BnbAgentSdkProvider().build_profile(
            agent_url="https://agent.example/status",
            mcp_url="https://agent.example/mcp",
        )
        self.assertEqual(profile.network, "bsc")
        self.assertEqual(profile.execution_provider, "twak")
        self.assertEqual(profile.signing_provider, "twak_local_keystore")
        self.assertEqual(len(profile.endpoints), 2)
        self.assertIn("decision-passport", profile.endpoints[0]["capabilities"])

    def test_bnb_agent_status_is_read_only(self):
        status = BnbAgentSdkProvider().build_server_status(
            agent_url="http://agent.example",
        )
        self.assertEqual(status["mode"], "direct_read_only")
        self.assertFalse(status["safety"]["signs_transactions"])
        self.assertFalse(status["safety"]["requires_private_key"])
        self.assertEqual(status["execution_provider"], "twak")
        self.assertIn("competition_loop_snapshot", status["capabilities"])

    def test_news_items_normalize_and_deduplicate(self):
        items = normalize_news_items(
            [
                {"title": "BNB upgrade", "body": "network upgrade", "url": "https://example/a"},
                {"title": "BNB upgrade duplicate", "body": "same", "url": "https://example/a"},
                {"title": "", "body": "", "url": "https://example/empty"},
                {"title": "Fallback", "snippet": "snippet body", "href": "https://example/b"},
            ],
        )
        self.assertEqual(len(items), 2)
        self.assertEqual(items[1].body, "snippet body")


if __name__ == "__main__":
    unittest.main()
