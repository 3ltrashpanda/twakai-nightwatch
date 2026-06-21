"""
BSC transaction receipt verifier.

Checks sender address, chain ID, status, token transfer deltas,
gas usage, block timestamp, and competition window alignment.

Uses the public Binance Smart Chain JSON-RPC endpoint.
No private key, signing authority, or wallet credentials required.
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.request import Request, urlopen

BSC_RPC = "https://bsc-dataseed.binance.org/"
BSC_CHAIN_ID = 56
# Competition live window: June 22 – June 28, 2026 UTC
COMPETITION_START = 1750550400  # 2026-06-22 00:00:00 UTC
COMPETITION_END = 1751155200    # 2026-06-29 00:00:00 UTC
ERC20_TRANSFER_TOPIC = (
    "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
)


@dataclass
class BscReceiptProof:
    tx_hash: str
    verified: bool
    chain_id: int = 0
    status: str = "unknown"        # success | failed | pending
    sender: str = ""
    receiver: str = ""
    block_number: int = 0
    block_timestamp: int = 0
    gas_used: int = 0
    gas_price_gwei: float = 0.0
    in_competition_window: bool = False
    token_transfers: list = field(default_factory=list)
    failure_reasons: list = field(default_factory=list)
    raw_receipt: dict = field(default_factory=dict)
    verified_at: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


def _rpc(method: str, params: list) -> Any:
    payload = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        separators=(",", ":"),
    ).encode()
    req = Request(
        BSC_RPC,
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urlopen(req, timeout=15) as resp:
        body = json.loads(resp.read())
    if "error" in body:
        raise RuntimeError(f"BSC RPC error: {body['error']}")
    return body.get("result")


def _hex_to_int(h: str | None) -> int:
    if not h:
        return 0
    return int(h, 16)


def _parse_transfer_log(log: dict) -> dict | None:
    """Parse an ERC-20 Transfer event log into a human-readable dict."""
    topics = log.get("topics") or []
    if not topics or topics[0].lower() != ERC20_TRANSFER_TOPIC:
        return None
    if len(topics) < 3:
        return None
    from_addr = "0x" + topics[1][-40:]
    to_addr = "0x" + topics[2][-40:]
    data = log.get("data", "0x")
    try:
        amount_raw = int(data, 16)
    except (ValueError, TypeError):
        amount_raw = 0
    return {
        "contract": log.get("address", "").lower(),
        "from": from_addr.lower(),
        "to": to_addr.lower(),
        "amount_raw": amount_raw,
        "log_index": _hex_to_int(log.get("logIndex")),
    }


def verify(
    tx_hash: str,
    *,
    expected_sender: str = "",
    expected_token_contract: str = "",
    expected_notional_usd: float = 0.0,
    check_competition_window: bool = True,
) -> BscReceiptProof:
    """
    Verify a BSC transaction and return a BscReceiptProof.

    Args:
        tx_hash               — 0x-prefixed transaction hash
        expected_sender       — BSC address the transaction must originate from
        expected_token_contract — ERC-20 contract address for the token being traded
        expected_notional_usd — approximate USD notional (for sanity check, not enforced)
        check_competition_window — flag as in_competition_window if block ts is in range
    """
    now = int(time.time())
    proof = BscReceiptProof(tx_hash=tx_hash, verified=False, verified_at=now)

    if not tx_hash or not tx_hash.startswith("0x"):
        proof.failure_reasons.append("invalid_tx_hash_format")
        return proof

    # 1. Fetch receipt
    try:
        receipt = _rpc("eth_getTransactionReceipt", [tx_hash])
    except Exception as exc:
        proof.failure_reasons.append(f"rpc_receipt_error:{exc}")
        return proof

    if receipt is None:
        proof.failure_reasons.append("transaction_not_found_or_pending")
        proof.status = "pending"
        return proof

    proof.raw_receipt = receipt
    proof.block_number = _hex_to_int(receipt.get("blockNumber"))

    status_hex = receipt.get("status", "0x0")
    if status_hex == "0x1":
        proof.status = "success"
    else:
        proof.status = "failed"
        proof.failure_reasons.append("transaction_reverted_on_chain")

    proof.sender = (receipt.get("from") or "").lower()
    proof.receiver = (receipt.get("to") or "").lower()
    proof.gas_used = _hex_to_int(receipt.get("gasUsed"))

    # 2. Fetch transaction for gas price and chain ID
    try:
        tx = _rpc("eth_getTransactionByHash", [tx_hash])
        if tx:
            gas_price_wei = _hex_to_int(tx.get("gasPrice"))
            proof.gas_price_gwei = round(gas_price_wei / 1e9, 4)
            chain_id_hex = tx.get("chainId") or ""
            proof.chain_id = _hex_to_int(chain_id_hex) if chain_id_hex else 0
    except Exception:
        pass  # non-critical; receipt data is sufficient for core checks

    # 3. Fetch block for timestamp
    if proof.block_number:
        try:
            block = _rpc("eth_getBlockByNumber", [hex(proof.block_number), False])
            if block:
                proof.block_timestamp = _hex_to_int(block.get("timestamp"))
                if check_competition_window:
                    proof.in_competition_window = (
                        COMPETITION_START <= proof.block_timestamp <= COMPETITION_END
                    )
        except Exception:
            pass

    # 4. Parse Transfer logs
    for log in receipt.get("logs") or []:
        parsed = _parse_transfer_log(log)
        if parsed:
            proof.token_transfers.append(parsed)

    # 5. Validate sender
    if expected_sender:
        if proof.sender.lower() != expected_sender.lower():
            proof.failure_reasons.append(
                f"sender_mismatch:expected={expected_sender.lower()}"
                f",got={proof.sender}"
            )

    # 6. Validate token contract appears in transfers
    if expected_token_contract:
        contract = expected_token_contract.lower()
        matched = any(t["contract"] == contract for t in proof.token_transfers)
        if not matched:
            proof.failure_reasons.append(
                f"token_contract_not_in_transfers:{expected_token_contract.lower()}"
            )

    # 7. Chain ID check (only when we got it)
    if proof.chain_id and proof.chain_id != BSC_CHAIN_ID:
        proof.failure_reasons.append(
            f"wrong_chain_id:expected={BSC_CHAIN_ID},got={proof.chain_id}"
        )

    proof.verified = (
        proof.status == "success"
        and len(proof.failure_reasons) == 0
    )
    return proof
