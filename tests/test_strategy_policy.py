from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from event_pipeline.strategy_policy import (
    compile_strategy_policy,
    load_strategy_policy,
    write_strategy_policy,
)
from event_pipeline.strategy_taxonomy import (
    RECOMMENDED_MISSING_STRATEGIES,
    strategy_category,
    strategy_profile,
)


class StrategyPolicyTests(unittest.TestCase):
    def test_compiles_versioned_policy_with_conservative_default(self):
        policy = compile_strategy_policy(
            "Promote EventLevelReclaim; "
            "improve EventMeanReversion and EventMomentumBreakout; "
            "discard EventTrendPullback"
        )

        self.assertEqual(policy.policy_version, 1)
        self.assertEqual(len(policy.policy_id), 24)
        self.assertEqual(
            policy.strategies["EventLevelReclaim"]["decision"],
            "promote",
        )
        self.assertEqual(
            policy.strategies["EventVolatilitySqueeze"]["decision"],
            "quarantine",
        )

    def test_policy_id_is_stable_for_whitespace_only_changes(self):
        first = compile_strategy_policy(
            "promote EventLevelReclaim; discard EventTrendPullback"
        )
        second = compile_strategy_policy(
            "  promote   EventLevelReclaim;\n discard EventTrendPullback  "
        )
        self.assertEqual(first.policy_id, second.policy_id)

    def test_rejects_unknown_or_conflicting_directives(self):
        with self.assertRaisesRegex(ValueError, "unknown strategy"):
            compile_strategy_policy("promote MadeUpStrategy")
        with self.assertRaisesRegex(ValueError, "conflicting decisions"):
            compile_strategy_policy(
                "promote EventLevelReclaim; discard EventLevelReclaim"
            )
        with self.assertRaisesRegex(ValueError, "unsupported policy directive"):
            compile_strategy_policy("trade aggressively")

    def test_json_round_trip_and_version_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            policy = compile_strategy_policy(
                "default discard; promote EventLevelReclaim"
            )
            write_strategy_policy(path, policy)
            loaded = load_strategy_policy(path)
            self.assertEqual(
                loaded["EventLevelReclaim"]["decision"],
                "promote",
            )
            self.assertEqual(
                loaded["EventMeanReversion"]["decision"],
                "discard",
            )

            payload = json.loads(path.read_text(encoding="ascii"))
            payload["policy_version"] = 2
            path.write_text(json.dumps(payload), encoding="ascii")
            with self.assertRaisesRegex(ValueError, "unsupported strategy policy"):
                load_strategy_policy(path)

    def test_loads_pair_specific_router_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            payload = {
                "policy_version": 1,
                "strategies": {
                    "EventLevelReclaim": {"decision": "improve"},
                },
                "pair_overrides": {
                    "BTC/USDT": {
                        "EventLevelReclaim": {
                            "decision": "promote",
                            "score_multiplier": 1.25,
                            "promote_fingerprints": ["event_vwap_reclaim"],
                        }
                    }
                },
            }
            path.write_text(json.dumps(payload), encoding="ascii")
            policy = load_strategy_policy(path)
            self.assertEqual(policy["EventLevelReclaim"]["decision"], "improve")
            self.assertEqual(
                policy["__pair_overrides__"]["BTC/USDT"]["EventLevelReclaim"]["decision"],
                "promote",
            )

    def test_strategy_taxonomy_classifies_core_and_legacy_strategies(self):
        self.assertEqual(strategy_category("EventMomentumBreakout"), "breakout_structure")
        self.assertEqual(strategy_category("EventLevelReclaim"), "level_reclaim")
        self.assertEqual(strategy_category("ElliotV5_SMA"), "legacy_experimental")
        self.assertEqual(strategy_profile("MadeUpStrategy").status, "needs_classification")
        missing = {row["name"] for row in RECOMMENDED_MISSING_STRATEGIES}
        self.assertIn("EventStructureBreakout", missing)
        self.assertIn("EventChannelReclaim", missing)


if __name__ == "__main__":
    unittest.main()
