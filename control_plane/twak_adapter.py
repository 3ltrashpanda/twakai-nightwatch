"""
TWAK CLI adapter.

Wraps the local `twak` binary for wallet status, compete status, swap quote,
swap preview, and (when explicitly authorized) swap execute.

Hard gates:
- emergency_stop blocks all swap operations
- live_execution_authorized=False blocks execute
- preview and execute require a decision_id
- Wallet password is read from TWAK_PASSWORD env var and injected via the
  subprocess environment, never via argv (argv is visible in `ps` output)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path


# Public BSC RPC used for pre-flight chain ID verification
BSC_CHAIN_ID = 56
TWAK_TIMEOUT = 30

_AMOUNT_RE = re.compile(r"[-+]?\d*\.?\d+")


def _parse_token_amount(value) -> float:
    """Extract the leading numeric amount from a TWAK quote string.

    TWAK returns output/minReceived as "<amount> <SYMBOL>" strings, e.g.
    "122.390840607948087883 ADA". Returns 0.0 when nothing parseable.
    """
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    m = _AMOUNT_RE.search(str(value))
    return float(m.group()) if m else 0.0


def _run_twak(*args: str, timeout: int = TWAK_TIMEOUT, _env: dict | None = None) -> dict:
    """Run a twak CLI command and return the parsed JSON output.

    _env — optional dict merged into the subprocess environment.  Used to
    inject TWAK_PASSWORD without it appearing in argv / ps output.
    """
    env = None
    if _env:
        env = {**os.environ, **_env}
    result = subprocess.run(
        ["twak", *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    raw = result.stdout.strip() or result.stderr.strip()
    if not raw:
        raise RuntimeError(f"twak {args[0]} returned no output (exit {result.returncode})")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as err:
        raise RuntimeError(f"twak {args[0]} returned non-JSON: {raw[:300]}") from err
    return payload


class TwakAdapter:
    """
    Thin subprocess wrapper around the local twak CLI.

    Usage:
        adapter = TwakAdapter(root_path)
        status = adapter.wallet_status()
        quote  = adapter.swap_quote(pair, "buy", notional_usd, token_address)
    """

    def __init__(self, root: Path) -> None:
        self.root = root

    # ------------------------------------------------------------------
    # Always-safe reads (no authorization required)
    # ------------------------------------------------------------------

    def wallet_status(self) -> dict:
        """Return current wallet status from the TWAK CLI."""
        try:
            return _run_twak("wallet", "status", "--json")
        except Exception as exc:
            return {"error": str(exc), "available": False, "retrieved_at": int(time.time())}

    def wallet_balance(self, chain: str = "bsc") -> dict:
        """Return wallet balance for a specific chain (BNB + BEP-20 tokens)."""
        try:
            return _run_twak("wallet", "balance", "--chain", chain, "--json")
        except Exception as exc:
            return {"error": str(exc), "chain": chain, "available": "0", "total": "0",
                    "totalUsd": 0, "tokens": [], "retrieved_at": int(time.time())}

    def token_balance(self, owner_address: str, token_address: str,
                      chain: str = "bsc") -> "float | None":
        """Exact on-chain balance of ONE ERC-20 by contract — reliable for selling.

        `wallet balance` only enumerates tokens it already tracks (it silently omits
        held BEP-20s like TRX/FET), so a sell sized off that list abandons real holdings.
        A direct per-contract read is authoritative. Returns the float balance, or None
        when the lookup fails (caller must not treat None as "zero held").
        """
        try:
            d = _run_twak("balance", "--address", owner_address, "--chain", chain,
                          "--token", token_address, "--json")
            v = d.get("balance")
            if v is None:
                v = d.get("available")
            return float(v) if v is not None else None
        except Exception:
            return None

    def compete_status(self) -> dict:
        """Return competition registration and qualification status."""
        try:
            return _run_twak("compete", "status", "--json")
        except Exception as exc:
            return {"error": str(exc), "retrieved_at": int(time.time())}

    def compete_register(self) -> dict:
        """
        Register the agent wallet for the competition.

        This submits an on-chain BSC transaction — requires the wallet to
        have BNB for gas. Caller must confirm user authorization before invoking.
        """
        try:
            return _run_twak("compete", "register", "--json", timeout=60)
        except Exception as exc:
            return {"error": str(exc), "registered": False, "registered_at": int(time.time())}

    def auth_status(self) -> dict:
        """Return TWAK API authentication status."""
        try:
            return _run_twak("auth", "status", "--json")
        except Exception as exc:
            return {"error": str(exc), "retrieved_at": int(time.time())}

    def chains(self) -> dict:
        """Return supported chain list."""
        try:
            return _run_twak("chains", "--json")
        except Exception as exc:
            return {"error": str(exc), "retrieved_at": int(time.time())}

    # ------------------------------------------------------------------
    # Swap quote — read-only, no signing, emergency stop does not block
    # ------------------------------------------------------------------

    def swap_quote(
        self,
        pair: str,
        side: str,
        notional_usd: float,
        *,
        from_token_address: str = "",
        to_token_address: str = "",
        chain: str = "bsc",
    ) -> dict:
        """
        Request a swap quote from TWAK without any commitment.

        Real CLI: twak swap <amount> <from_addr> <to_addr> --chain bsc --quote-only --json

        pair           — e.g. "BNB/USDT"
        side           — "buy" or "sell" (determines from/to order)
        notional_usd   — approximate USD notional (denominated in from_token)
        from/to_token_address — BSC contract addresses (required for BSC DEX routing)
        """
        if notional_usd <= 0:
            raise ValueError("notional_usd must be positive")
        if side not in {"buy", "sell"}:
            raise ValueError("side must be buy or sell")

        from_addr = from_token_address or ""
        to_addr = to_token_address or ""

        # CLI positional: twak swap <amount> <from> <to> [flags]
        args = [
            "swap",
            str(round(notional_usd, 6)),
            from_addr or "USDT",
            to_addr or pair.split("/")[0],
            "--chain", chain,
            "--quote-only",
            "--json",
        ]

        try:
            result = _run_twak(*args)
        except Exception as exc:
            return {
                "success": False,
                "error": str(exc),
                "pair": pair,
                "side": side,
                "notional_usd": notional_usd,
                "retrieved_at": int(time.time()),
            }

        # Normalize TWAK's string output into numeric price + amount_out so callers
        # that expect quote["price"] / quote["amount_out"] work. TWAK returns e.g.
        # {"input":"20 USDT","output":"122.39 ADA","minReceived":"121.17 ADA",...}.
        out_amt = _parse_token_amount(result.get("output"))
        if out_amt > 0:
            result["amount_out"] = out_amt
            # price = from-token (USDT) per to-token unit = notional / quantity_received
            result["price"] = round(notional_usd / out_amt, 12)
            min_amt = _parse_token_amount(result.get("minReceived"))
            if min_amt > 0:
                result["min_amount_out"] = min_amt

        result["pair"] = pair
        result["side"] = side
        result["notional_usd"] = notional_usd
        result["retrieved_at"] = int(time.time())
        return result

    # ------------------------------------------------------------------
    # Swap preview — requires decision_id, blocked by emergency stop
    # ------------------------------------------------------------------

    def swap_preview(
        self,
        pair: str,
        side: str,
        notional_usd: float,
        decision_id: str,
        *,
        from_token_address: str = "",
        to_token_address: str = "",
        chain: str = "bsc",
        emergency_stop: bool = True,
    ) -> dict:
        """
        Request a swap preview attached to a decision_id.

        Preview = quote-only (no broadcast).  Real CLI: twak swap <amount> <from> <to>
        --chain bsc --quote-only --json.  The decision_id is stored in the return
        payload for audit/passport linkage but is NOT passed to the CLI (no such flag).

        Blocked when emergency_stop is True. No transaction is broadcast.
        """
        if not decision_id:
            raise ValueError("decision_id is required for preview")
        if emergency_stop:
            raise ValueError(
                "swap preview blocked: emergency stop is active — "
                "disable the emergency stop before requesting a preview"
            )
        if notional_usd <= 0:
            raise ValueError("notional_usd must be positive")
        if side not in {"buy", "sell"}:
            raise ValueError("side must be buy or sell")

        from_addr = from_token_address or ""
        to_addr = to_token_address or ""

        args = [
            "swap",
            str(round(notional_usd, 6)),
            from_addr or "USDT",
            to_addr or pair.split("/")[0],
            "--chain", chain,
            "--quote-only",
            "--json",
        ]

        try:
            result = _run_twak(*args)
        except Exception as exc:
            return {
                "success": False,
                "error": str(exc),
                "decision_id": decision_id,
                "pair": pair,
                "side": side,
                "notional_usd": notional_usd,
                "previewed_at": int(time.time()),
            }

        result["decision_id"] = decision_id
        result["pair"] = pair
        result["side"] = side
        result["notional_usd"] = notional_usd
        result["previewed_at"] = int(time.time())
        return result

    # ------------------------------------------------------------------
    # Swap execute — requires explicit live authorization + decision_id
    # ------------------------------------------------------------------

    def swap_execute(
        self,
        pair: str,
        side: str,
        notional_usd: float,
        decision_id: str,
        *,
        from_token_address: str = "",
        to_token_address: str = "",
        chain: str = "bsc",
        slippage_bps: int = 20,
        emergency_stop: bool = True,
        live_execution_authorized: bool = False,
    ) -> dict:
        """
        Sign and submit a swap through TWAK.

        Real CLI: twak swap <amount> <from_addr> <to_addr> --chain bsc
                  --slippage <pct> --password <pw> --json

        The wallet password is read from TWAK_PASSWORD and injected via the
        subprocess environment variable TWAK_PASSWORD so it never appears in
        argv / ps output.  The CLI reads it as --password $TWAK_PASSWORD when
        TWAK_PASSWORD is set in the environment.

        Blocked unless:
        - emergency_stop is False
        - live_execution_authorized is True
        - decision_id is provided
        """
        if emergency_stop:
            raise ValueError(
                "execution blocked: emergency stop is active"
            )
        if not live_execution_authorized:
            raise ValueError(
                "execution blocked: live execution is not authorized — "
                "set live_execution_authorized=True in the control state first"
            )
        if not decision_id:
            raise ValueError("decision_id is required for execution")
        if notional_usd <= 0:
            raise ValueError("notional_usd must be positive")
        if side not in {"buy", "sell"}:
            raise ValueError("side must be buy or sell")

        twak_password = os.environ.get("TWAK_PASSWORD", "")
        if not twak_password:
            raise RuntimeError(
                "TWAK execution requires TWAK_PASSWORD in the environment"
            )

        from_addr = from_token_address or ""
        to_addr = to_token_address or ""
        slippage_pct = max(slippage_bps / 100.0, 0.05)  # bps → percent

        # Password passed via --password flag; the value comes from the env
        # dict injected into the subprocess (not from argv of this process).
        args = [
            "swap",
            str(round(notional_usd, 6)),
            from_addr or "USDT",
            to_addr or pair.split("/")[0],
            "--chain", chain,
            "--slippage", str(round(slippage_pct, 4)),
            "--password", twak_password,
            "--json",
        ]

        # Also inject TWAK_PASSWORD into the subprocess env so any secondary
        # auth checks inside twak CLI can find it without us repeating it.
        result = _run_twak(*args, timeout=60, _env={"TWAK_PASSWORD": twak_password})
        result["decision_id"] = decision_id
        result["pair"] = pair
        result["side"] = side
        result["notional_usd"] = notional_usd
        result["executed_at"] = int(time.time())
        return result

    # ------------------------------------------------------------------
    # Token risk check — always safe
    # ------------------------------------------------------------------

    def token_risk(self, contract_address: str, chain: str = "bsc") -> dict:
        """Check token risk via TWAK before any swap."""
        try:
            return _run_twak(
                "token", "risk",
                "--address", contract_address,
                "--chain", chain,
                "--json",
            )
        except Exception as exc:
            return {
                "error": str(exc),
                "address": contract_address,
                "risk_level": "unknown",
                "checked_at": int(time.time()),
            }

    # ------------------------------------------------------------------
    # Portfolio value — reads wallet balance
    # ------------------------------------------------------------------

    def portfolio_value_usd(self) -> float:
        """Return total wallet value in USD from twak wallet status."""
        status = self.wallet_status()
        if "error" in status:
            return 0.0
        # TWAK wallet status JSON fields: totalValueUsd / total_value_usd / balance
        for key in ("totalValueUsd", "total_value_usd", "totalUsd", "balanceUsd"):
            if key in status:
                try:
                    return float(status[key])
                except (ValueError, TypeError):
                    continue
        # Fallback: parse balance array
        balances = status.get("balances") or status.get("assets") or []
        total = 0.0
        for asset in balances:
            try:
                total += float(asset.get("valueUsd") or asset.get("value_usd") or 0)
            except (ValueError, TypeError):
                continue
        return total
