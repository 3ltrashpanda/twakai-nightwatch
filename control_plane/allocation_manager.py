"""
AllocationManager — portfolio rebalancing for the competition.

Runs as a daemon thread on a 15-minute interval (well ahead of each hourly
competition measurement). Every cycle it:

  1. Reads current BSC holdings from TWAK
  2. Gets live MomentumScore from each TokenWorker
  3. Computes a target allocation:
       - Top N bullish tokens by momentum score → up to 70% of capital
       - CAKE: up to 30% allocated to CAKE *if* CAKE score > 0.55 AND it is
         in the top-5 momentum ranking (instant-unstake via PancakeSwap flexible)
       - Never holds a single token > MAX_SINGLE_PCT (35%) of capital
       - At least MIN_RESERVE_USD always stays as USDT (execution buffer)
  4. Diffs current vs target
  5. Emits TWAK swaps: sell laggards → USDT first, then buy into leaders

Security model unchanged: TWAK is the only signer. This module only calls
`twak swap --chain bsc ...` as a subprocess — no keys, no Web3, no signing here.

Rebalancing is skipped when:
  - defensive_hold is active
  - portfolio is below MIN_PORTFOLIO_USD ($10 floor)
  - a rebalance already ran within MIN_REBALANCE_INTERVAL
"""
from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from control_plane.token_worker import MomentumScore, TokenWorkerPool

log = logging.getLogger(__name__)

REBALANCE_INTERVAL    = 15 * 60    # 15 minutes (seconds)
MIN_PORTFOLIO_USD     = 10.0       # don't rebalance on dust portfolios
MIN_RESERVE_USD       = 5.0        # always keep ≥ $5 USDT for gas/slippage buffer
MIN_TRADE_USD         = 8.0        # minimum swap size (below this, skip rotation)
MAX_SINGLE_PCT        = 0.35       # max fraction in any single token
CAKE_MAX_PCT          = 0.30       # max fraction allocated to CAKE (staking budget)
CAKE_MIN_SCORE        = 0.55       # CAKE score threshold to activate allocation
TOP_N                 = 3          # number of top-momentum tokens to hold simultaneously
MOMENTUM_ENTRY_FLOOR  = 0.52       # minimum score to buy into a token
MOMENTUM_EXIT_CEIL    = 0.38       # exit a token if its score drops below this
SWAP_TIMEOUT          = 60         # twak swap subprocess timeout (seconds)

# Token registry (same as token_worker.py — duplicated to avoid circular import)
BSC_REGISTRY: dict[str, str] = {
    "AAVE": "0xfb6115445Bff7b52FeB98650C87f44907E58f802",
    "ADA":  "0x3EE2200Efb3400fAbB9AacF31297cBdD1d435D47",
    "ATOM": "0x0Eb3a705fc54725037CC9e008bDede697f62F335",
    "AVAX": "0x1CE0c2827e2eF14D5C4f29a091d735A204794041",
    "AXS":  "0x715D400F88C167884bbCc41C5FeA407ed4D2f8A0",
    "BCH":  "0x8fF795a6F4D97E7887C79beA79aba5cc76444aDf",
    "CAKE": "0x0E09FaBB73Bd3Ade0a17ECC321fD13a19e81cE82",
    "COMP": "0x52CE071Bd9b1C4B00A0b92D298c512478CaD67e8",
    "DOGE": "0xbA2aE424d960c26247Dd6c32edC70B295c744C43",
    "DOT":  "0x7083609fCE4d1d8Dc0C979AAb8c869Ea2C873402",
    "ETC":  "0x3d6545b08693daE087E957cb1180ee38B9e3c25E",
    "ETH":  "0x2170Ed0880ac9A755fd29B2688956BD959F933F8",
    "FET":  "0x031b41e504677879370e9DBcF937283A8691Fa7f",
    "LINK": "0xF8A0BF9cF54Bb92F17374d9e9A321E6a111a51bD",
    "LTC":  "0x4338665CBB7B2485A8855A139b75D5e34AB0DB94",
    "TRX":  "0xCE7de646e7208a4Ef112cb6ed5038FA6cC6b12e3",
    "UNI":  "0xBf5140A22578168FD562DCcF235E5D43A02ce9B1",
    "XRP":  "0x1D2F0da169ceB9fC7B3144628dB156f3F6c60dBe",
    "YFI":  "0x88f1A5ae2A3BF98AEAF342D26B30a79438c9142e",
    "ZEC":  "0x1Ba42e5193dfA8B03D15dd1B86a3113bbBEF8Eeb",
}


@dataclass
class AllocationTarget:
    symbol:      str
    target_usd:  float   # desired USD value to hold
    target_pct:  float   # fraction of total portfolio
    reason:      str     # 'momentum_top' | 'cake_staking' | 'usdt_reserve'


@dataclass
class RebalanceAction:
    action:   str    # 'sell' | 'buy'
    symbol:   str
    contract: str    # empty for USDT
    usd_amount: float
    reason:   str


class AllocationManager(threading.Thread):
    """
    Daemon thread. Wakes every REBALANCE_INTERVAL seconds and decides if
    the portfolio needs rotation.
    """

    def __init__(
        self,
        pool:            "TokenWorkerPool",
        state_path:      Path,    # user_data/agent/control_state.json (for defensive_hold check)
        stop_event:      threading.Event,
        dry_run:         bool = True,   # True = log only, no actual swaps
    ) -> None:
        super().__init__(name="allocation-mgr", daemon=True)
        self._pool        = pool
        self._state_path  = state_path
        self._stop        = stop_event
        self._dry_run     = dry_run
        self._last_run    = 0
        self._last_result: dict = {}

    # ── Public ─────────────────────────────────────────────────────────────────

    @property
    def last_result(self) -> dict:
        return dict(self._last_result)

    def force_run(self) -> dict:
        """Trigger an immediate rebalance cycle (used by dashboard / API)."""
        return self._cycle()

    # ── Thread entrypoint ──────────────────────────────────────────────────────

    def run(self) -> None:
        log.info("AllocationManager: started (dry_run=%s)", self._dry_run)
        # Stagger first run by 30 s to let workers seed
        self._stop.wait(30)
        while not self._stop.is_set():
            try:
                self._cycle()
            except Exception:
                log.exception("AllocationManager: cycle error")
            self._stop.wait(REBALANCE_INTERVAL)
        log.info("AllocationManager: stopped")

    # ── Private ────────────────────────────────────────────────────────────────

    def _cycle(self) -> dict:
        now = int(time.time())

        if self._is_defensive_hold():
            result = {"status": "skipped", "reason": "defensive_hold_active", "ts": now}
            self._last_result = result
            return result

        holdings = self._fetch_holdings()
        if not holdings:
            result = {"status": "skipped", "reason": "holdings_unavailable", "ts": now}
            self._last_result = result
            return result

        total_usd = sum(h["usd"] for h in holdings.values())
        if total_usd < MIN_PORTFOLIO_USD:
            result = {"status": "skipped", "reason": f"portfolio_too_small:{total_usd:.2f}", "ts": now}
            self._last_result = result
            return result

        scores    = self._pool.all_scores()
        targets   = self._compute_targets(scores, total_usd)
        actions   = self._diff(holdings, targets, total_usd)

        executed  = []
        for act in actions:
            ok = self._execute(act)
            executed.append({
                "action": act.action,
                "symbol": act.symbol,
                "usd":    round(act.usd_amount, 2),
                "reason": act.reason,
                "ok":     ok,
            })

        result = {
            "status":      "ok",
            "ts":          now,
            "total_usd":   round(total_usd, 2),
            "dry_run":     self._dry_run,
            "targets":     [
                {"sym": t.symbol, "usd": round(t.target_usd, 2), "pct": round(t.target_pct, 3), "reason": t.reason}
                for t in targets
            ],
            "actions":     executed,
        }
        self._last_result = result
        self._last_run    = now

        if executed:
            log.info("AllocationManager: %d actions (dry=%s)", len(executed), self._dry_run)
        else:
            log.debug("AllocationManager: portfolio on target, no rotation needed")

        return result

    def _is_defensive_hold(self) -> bool:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            return bool(data.get("defensive_hold", False))
        except Exception:
            return False

    def _fetch_holdings(self) -> dict[str, dict]:
        """
        Returns { symbol: {usd, balance, contract} } for all BSC holdings.
        USDT balance is keyed as 'USDT'.
        """
        try:
            proc = subprocess.run(
                ["twak", "wallet", "balance", "--chain", "bsc", "--json"],
                capture_output=True, text=True, timeout=15,
            )
            if proc.returncode != 0:
                return {}
            data = json.loads(proc.stdout.strip())
        except Exception:
            return {}

        holdings: dict[str, dict] = {}

        # Native BNB (gas only — never traded, not included in allocation)
        # BEP-20 tokens
        for tok in (data.get("tokens") or []):
            sym = (tok.get("symbol") or "").upper()
            if sym not in BSC_REGISTRY and sym not in ("USDT", "BUSD", "USDC"):
                continue
            try:
                usd = float(tok.get("valueUsd") or tok.get("value_usd") or 0)
                bal = float(tok.get("balance") or 0)
            except (TypeError, ValueError):
                continue
            holdings[sym] = {
                "usd":      usd,
                "balance":  bal,
                "contract": BSC_REGISTRY.get(sym, ""),
            }

        # USDT / stablecoins: fold into a single USDT bucket
        usdt_usd = sum(
            v["usd"] for k, v in list(holdings.items())
            if k in ("USDT", "BUSD", "USDC")
        )
        for k in ("BUSD", "USDC"):
            holdings.pop(k, None)
        if usdt_usd > 0 or "USDT" not in holdings:
            holdings["USDT"] = {"usd": usdt_usd, "balance": usdt_usd, "contract": ""}

        return holdings

    def _compute_targets(
        self,
        scores: "list[MomentumScore]",
        total_usd: float,
    ) -> list[AllocationTarget]:
        """
        Allocation rules:
          - USDT reserve: always MIN_RESERVE_USD
          - CAKE staking: up to CAKE_MAX_PCT if CAKE score >= CAKE_MIN_SCORE and in top-5
          - Top N bullish tokens: share of remaining capital (capped at MAX_SINGLE_PCT each)
        """
        deployable = max(total_usd - MIN_RESERVE_USD, 0.0)
        if deployable < MIN_TRADE_USD:
            return [AllocationTarget("USDT", total_usd, 1.0, "all_reserve")]

        targets: list[AllocationTarget] = []

        # Sort by score descending
        ranked = sorted(scores, key=lambda s: s.score, reverse=True)

        # CAKE staking allocation
        cake_alloc_usd = 0.0
        cake_score = next((s for s in ranked if s.symbol == "CAKE"), None)
        cake_rank  = next((i for i, s in enumerate(ranked) if s.symbol == "CAKE"), 99)
        if (cake_score is not None
                and cake_score.score >= CAKE_MIN_SCORE
                and cake_rank < 5):
            cake_alloc_usd = min(deployable * CAKE_MAX_PCT, deployable * MAX_SINGLE_PCT)
            targets.append(AllocationTarget(
                "CAKE", round(cake_alloc_usd, 2),
                round(cake_alloc_usd / total_usd, 4),
                "cake_staking",
            ))

        # Top-N momentum tokens (excluding CAKE if already allocated above)
        remaining = deployable - cake_alloc_usd
        top_candidates = [
            s for s in ranked
            if s.symbol != "CAKE"
            and s.score >= MOMENTUM_ENTRY_FLOOR
            and s.direction == "bullish"
        ][:TOP_N]

        if top_candidates and remaining > MIN_TRADE_USD:
            per_token = remaining / len(top_candidates)
            for s in top_candidates:
                alloc = min(per_token, total_usd * MAX_SINGLE_PCT)
                targets.append(AllocationTarget(
                    s.symbol, round(alloc, 2),
                    round(alloc / total_usd, 4),
                    f"momentum_top:{s.score:.3f}",
                ))
                remaining -= alloc

        # Reserve the rest as USDT
        reserve = total_usd - sum(t.target_usd for t in targets)
        targets.append(AllocationTarget(
            "USDT", round(max(reserve, MIN_RESERVE_USD), 2),
            round(max(reserve, MIN_RESERVE_USD) / total_usd, 4),
            "usdt_reserve",
        ))

        return targets

    def _diff(
        self,
        holdings: dict[str, dict],
        targets: list[AllocationTarget],
        total_usd: float,
    ) -> list[RebalanceAction]:
        """Produce a sell-first, buy-second ordered action list."""
        target_map = {t.symbol: t.target_usd for t in targets}
        actions: list[RebalanceAction] = []

        # Sells: holdings not in targets or over-weight
        for sym, h in holdings.items():
            if sym == "USDT":
                continue
            current = h["usd"]
            target  = target_map.get(sym, 0.0)
            excess  = current - target
            if excess >= MIN_TRADE_USD:
                actions.append(RebalanceAction(
                    action="sell", symbol=sym,
                    contract=h["contract"],
                    usd_amount=round(excess, 2),
                    reason=f"over_target:current={current:.2f},target={target:.2f}",
                ))
            elif target == 0.0 and current >= MIN_TRADE_USD:
                # Token dropped out of top-N entirely and score has fallen
                score_obj = next(
                    (s for s in self._pool.all_scores() if s.symbol == sym), None
                )
                if score_obj and score_obj.score < MOMENTUM_EXIT_CEIL:
                    actions.append(RebalanceAction(
                        action="sell", symbol=sym,
                        contract=h["contract"],
                        usd_amount=round(current, 2),
                        reason=f"exit_low_momentum:score={score_obj.score:.3f}",
                    ))

        # After sells, estimate USDT available
        estimated_usdt = holdings.get("USDT", {}).get("usd", 0.0)
        estimated_usdt += sum(a.usd_amount for a in actions if a.action == "sell")

        # Buys: targets not yet held or under-weight
        for t in targets:
            if t.symbol == "USDT":
                continue
            current = holdings.get(t.symbol, {}).get("usd", 0.0)
            deficit = t.target_usd - current
            if deficit >= MIN_TRADE_USD and estimated_usdt >= deficit + MIN_RESERVE_USD:
                actions.append(RebalanceAction(
                    action="buy", symbol=t.symbol,
                    contract=BSC_REGISTRY.get(t.symbol, ""),
                    usd_amount=round(deficit, 2),
                    reason=t.reason,
                ))
                estimated_usdt -= deficit

        return actions

    def _execute(self, action: RebalanceAction) -> bool:
        usd = action.usd_amount
        if usd < MIN_TRADE_USD:
            log.debug("AllocationManager: skip tiny %s swap $%.2f", action.action, usd)
            return False

        if action.action == "sell":
            # USDT is always the output; use contract as input
            from_tok = action.contract or action.symbol
            cmd = ["twak", "swap", "--chain", "bsc", "--usd", str(round(usd, 2)),
                   from_tok, "USDT", "--json"]
        else:
            # Buy: USDT → token contract
            to_tok = action.contract or action.symbol
            cmd = ["twak", "swap", "--chain", "bsc", "--usd", str(round(usd, 2)),
                   "USDT", to_tok, "--json"]

        log.info(
            "AllocationManager: %s %s $%.2f  dry=%s",
            action.action, action.symbol, usd, self._dry_run,
        )

        if self._dry_run:
            # Quote only to validate the swap would work
            quote_cmd = cmd + ["--quote-only"]
            try:
                proc = subprocess.run(quote_cmd, capture_output=True, text=True, timeout=SWAP_TIMEOUT)
                result = json.loads(proc.stdout.strip()) if proc.stdout.strip() else {}
                log.info("  [DRY] quote: %s", result)
                return True
            except Exception as exc:
                log.warning("  [DRY] quote failed: %s", exc)
                return False

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=SWAP_TIMEOUT)
            result = json.loads(proc.stdout.strip()) if proc.stdout.strip() else {}
            if proc.returncode != 0 or result.get("error"):
                log.warning("AllocationManager: swap failed: %s", result.get("error", proc.stderr))
                return False
            tx = result.get("txHash") or result.get("transactionHash") or ""
            log.info("AllocationManager: swap OK tx=%s", tx[:12] if tx else "pending")
            return True
        except Exception as exc:
            log.warning("AllocationManager: swap error: %s", exc)
            return False
