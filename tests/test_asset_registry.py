from __future__ import annotations

import unittest

from event_pipeline.asset_registry import BSC_NATIVE_CONTRACT, build_registry


class AssetRegistryTests(unittest.TestCase):
    def test_verified_sponsor_identity_remains_blocked_without_pool(self):
        registry = build_registry(
            ["ABC"],
            cmc_rows={
                "ABC": [{"id": 42, "symbol": "ABC", "name": "Alpha", "slug": "alpha"}]
            },
            trust_wallet_rows={
                "ABC": [{
                    "symbol": "ABC",
                    "asset_id": "c20000714_t0xabc",
                    "verifiers": ["trustwallet"],
                }]
            },
            generated_at=100,
        )
        asset = registry["assets"][0]
        self.assertEqual(asset["cmc_id"], 42)
        self.assertEqual(asset["bsc_identity_status"], "verified")
        self.assertFalse(asset["execution_eligible"])
        self.assertIn("pancakeswap_pool_unresolved", asset["block_reasons"])

    def test_ambiguous_trust_wallet_contracts_fail_closed(self):
        registry = build_registry(
            ["ABC"],
            cmc_rows={"ABC": [{"id": 42, "symbol": "ABC"}]},
            trust_wallet_rows={
                "ABC": [
                    {
                        "symbol": "ABC",
                        "asset_id": "c20000714_t0xaaa",
                        "verifiers": ["trustwallet"],
                    },
                    {
                        "symbol": "ABC",
                        "asset_id": "c20000714_t0xbbb",
                        "verifiers": ["trustwallet"],
                    },
                ]
            },
        )
        asset = registry["assets"][0]
        self.assertEqual(asset["bsc_identity_status"], "ambiguous")
        self.assertIn("trust_wallet_bsc_ambiguous", asset["block_reasons"])

    def test_configured_mapping_is_provisional_not_verified(self):
        registry = build_registry(
            ["ABC"],
            configured_asset_ids={"ABC": "c20000714_t0xabc"},
            configured_contracts={"ABC": "0xabc"},
        )
        self.assertEqual(registry["assets"][0]["bsc_identity_status"], "provisional")

    def test_bnb_native_contract_uses_evm_sentinel(self):
        registry = build_registry(
            ["BNB"],
            cmc_rows={"BNB": [{"id": 1839, "symbol": "BNB"}]},
            trust_wallet_rows={
                "BNB": [{
                    "symbol": "BNB",
                    "asset_id": "c714",
                    "verified": True,
                }]
            },
        )
        self.assertEqual(registry["assets"][0]["bsc_contract"], BSC_NATIVE_CONTRACT)


if __name__ == "__main__":
    unittest.main()
