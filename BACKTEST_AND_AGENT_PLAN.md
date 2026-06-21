# Backtest and Trading Agent Project Plan

## Current Findings

This workspace runs Freqtrade through `docker-compose.yml` using the stable image, `user_data/config.json`, Binance US, spot mode, dry-run enabled, and `SampleStrategy` as the default runtime strategy.

Verified state as of 2026-06-05:

- Top-level active strategy candidates now include the legacy/imported candidates plus the event overlay pack: `E0V1E_20231004_085308`, `ElliotV5_SMA`, `GeneTrader_gen5_1734993636_5978`, `IntradayMomentum`, `ScalpingMARibbon`, and six `Event*` overlay strategies.
- `BigZ07`, `ichiV1`, `Proton`, `AlexNexusForgeV8AIV2`, `cryptocue`, and the copied `freqtrade-stuff` pool were moved to `user_data/quarantine/strategies/` because they are legacy, config-blocked, hyperopt-only, unvalidated, or reference code under the current Freqtrade image.
- `user_data/quarantine/strategies/freqtrade-stuff/` contains the large reference pool: 429 Python files total, 414 files with `IStrategy` classes, and known syntax/import/dependency failures. Treat this folder as source material for one-at-a-time ports, not as production strategy code.
- Binance US candle files are present under `user_data/data/binanceus` for the benchmark pairs across 1m, 3m, 5m, 15m, and 1h.
- The Binance US exchange metadata issue is resolved in the current container; `curl https://api.binance.us/api/v3/exchangeInfo` works inside Docker and Freqtrade can load markets.
- A bounded `E0V1E_20231004_085308` smoke backtest now completes for `20260401-20260601`. It produced only 2 trades, total profit `-0.06%`, profit factor `0.12`, and should be treated only as a plumbing check, not strategy evidence.
- The benchmark config now uses `entry_pricing.price_side = "other"` and `exit_pricing.price_side = "other"` because `E0V1E` uses market entry and exit orders.
- `scripts/rank_backtest_results.py` now reads current Freqtrade `.zip` exports as well as loose JSON files.
- Production-readiness details are tracked in `reports/strategy_production_readiness.md`.
- Event overlay details are tracked in `reports/event_strategy_overlays.md`.

## Project Goals

1. Build a repeatable backtest harness for every loadable strategy.
2. Build a technical-event reaction dataset for whitelisted pairs.
3. Rank strategies by the regimes and event combinations where they actually work.
4. Route live pair/coin state to the best current strategy overlay.
5. Ship a Track 1 autonomous trading agent first, with Track 2 produced as the strategy-skill/research artifact from the same system.

## Architecture Direction

Keep the trading system object-oriented and modular. The core domain model should not depend on any agent framework:

- `TechnicalEvent`: a detected event such as RSI threshold, MACD cross, VWAP reclaim, moving-average cross, weekly/monthly/yearly high, volatility expansion, or volume impulse.
- `MarketContext`: pair, timeframe, trend, volatility, liquidity, volume regime, BTC/market backdrop, distance from key levels, and recent event history.
- `EventReaction`: forward return, max favorable excursion, max adverse excursion, time-to-peak, target/stop hit order, and competing events.
- `StrategyFingerprint`: the event/context profile where a strategy historically performs well or fails.
- `StrategyRouter`: maps current pair state to a strategy overlay and confidence score.
- `RiskManager`: enforces exposure, drawdown, slippage, token-risk, chain, wallet, and approval constraints.
- `ExecutionAdapter`: converts approved intents into dry-run or live TWAK actions.

Use LangGraph as the orchestration framework for the autonomous agent team. The reason is control: LangGraph is a low-level, stateful orchestration framework for long-running agents and custom workflows, which fits a trading system better than a purely conversational crew. LLM-backed agents can be plugged into graph nodes where judgment is useful, but price/event detection, scoring, routing, and risk gates should remain deterministic Python services.

Initial agent roles:

- `MarketDataAgent`: gathers CMC/TWAK/exchange data and normalizes pair snapshots.
- `TechnicalEventAgent`: detects standardized technical events across the whitelist.
- `ReactionResearchAgent`: builds event-reaction history and pair sensitivity profiles.
- `StrategyReadinessAgent`: ports, validates, or discards strategies.
- `StrategyRouterAgent`: selects the current strategy overlay from event/context sensitivity.
- `RiskOfficerAgent`: applies hard risk gates and produces an auditable decision.
- `ExecutionAgent`: sends only approved dry-run/live TWAK actions.
- `SupervisorAgent`: coordinates graph state, retries, handoffs, and human approval gates.

## Phase 1: Data and Strategy Gate

Create an explicit benchmark universe instead of relying only on a live `VolumePairList`. Start with 10-20 liquid Binance US pairs, then save the selected whitelist in a benchmark config file.

Download data for every required timeframe:

```bash
./scripts/download_benchmark_data.sh
```

Run an import gate before any backtest batch:

```bash
./scripts/list_loadable_strategies.sh
```

The legacy matrix should keep `SampleStrategy` as a control baseline only. The adaptive Track 1 path should prioritize the six `Event*` overlays because they emit stable event tags that can be mapped to pair-specific reaction data.

The benchmark config is `user_data/configs/backtest/binanceus_spot_benchmark.json`. It uses 20 currently active Binance US USDT spot pairs, static pair selection, disabled Telegram/API features, and dummy benchmark-only API fields.

## Phase 2: Event-Reaction Dataset and Backtest Matrix

Do not repeat identical backtests and call that robustness. Backtests should produce two artifacts: strategy performance rankings and event-reaction records that explain why a strategy worked.

For each whitelisted pair and timeframe, detect:

- Moving-average crosses and slope changes.
- RSI threshold crosses and divergences.
- MACD line/signal/histogram transitions.
- VWAP reclaim/rejection and distance-from-VWAP bands.
- Bollinger/Keltner touches and volatility squeeze/expansion.
- High/low of week, month, year, and local structure breaks.
- Volume impulses, relative volume changes, and liquidity/spread stress where available.

For every event occurrence, store context and reaction windows:

- Forward returns over short/medium horizons.
- Max favorable and adverse excursion.
- Time-to-peak and time-to-drawdown.
- Whether target or stop would have hit first.
- Nearby competing or confirming events.
- Current regime classification and market-wide context.

Then run each strategy across independent slices:

- Recent: last 30, 90, and 180 days.
- Regimes: bullish, bearish, sideways, high-volatility.
- Pair sets: top-volume majors, mid-cap alts, and a combined basket.
- Friction stress: default fee assumptions plus higher fee/slippage simulations where supported.

Primary command shape:

```bash
./scripts/backtest_matrix.sh
```

Store each run with strategy, timerange, pair universe, config hash, and result path. The script writes `reports/backtests/backtest_matrix_status.csv`, continues after individual failures, and refreshes `reports/strategy_rankings.md` from exported JSON files at the end.

## Phase 3: Ranking Criteria

Rank by risk-adjusted survival, not only total profit. Required metrics:

- Net profit and profit factor.
- Max drawdown and drawdown duration.
- Trades per day and minimum sample size.
- Win rate, average win/loss, expectancy.
- Best/worst pair contribution.
- Average trade duration and capital lockup.
- Sensitivity across windows and pair universes.

Suggested decision tiers:

- **Promote**: profitable in most slices, controlled drawdown, enough trades.
- **Improve**: promising but fragile, overtrades, or needs stop/ROI tuning.
- **Quarantine**: import issues, missing config, FreqAI-only setup, or low sample.
- **Discard**: repeat losses, extreme drawdown, stale API usage, or unfixable bias.

## Phase 4: Improvement Loop

For promoted and improve-tier strategies:

- Run focused hyperopt on buy/sell spaces, ROI, and stoploss separately.
- Add walk-forward validation: optimize on one period, test on the next.
- Port quarantined strategies one at a time only when they add a distinct event/reaction profile.
- Fix config mismatches before judging `Proton`; it expects `proton_parameters` and FreqAI config that are not present in the current `config.json`.
- Keep `SampleStrategy` only as a control baseline, not a competition candidate.

The first hyperopt implementation is `user_data/hyperopts/risk_adjusted_hyperopt_loss.py`, exposed as `RiskAdjustedHyperOptLoss`. It rewards profit while penalizing drawdown, downside volatility, low trade count, long average duration, and pair concentration. Run it with:

```bash
./scripts/hyperopt_matrix.sh
```

Hyperopt readiness:

- `E0V1E_20231004_085308`: active default for first-pass buy-space hyperopt with 4 buy parameters.
- `SampleStrategy`: hyperoptable control only; include manually with `STRATEGIES="SampleStrategy"`.
- `ichiV1`, `BigZ07`, and `Proton`: quarantined until individually ported/configured and validated.

## Trust Wallet Integration Track

Local status:

- `twak` is installed at `0.17.0`.
- Auth is configured from local file credentials.
- Agent wallet exists for 25 chains.
- Wallet password is not stored, so competition status and automated execution currently fail with `PASSWORD_MISSING`.

Required setup:

```bash
twak wallet keychain save --password <pw>
twak auth status --json
twak wallet status --json
twak compete status --json
```

Use Trust Wallet in three layers:

1. **Market and risk data**: `twak price`, `twak trending`, `twak search`, and `twak risk <assetId> --json`.
2. **Agent execution**: `twak automate add`, `twak watch --dry-run`, then one supervised `twak serve --watch` process if using MCP.
3. **SDK path**: use Wallet Core or Web3 Provider only if building a custom TypeScript/Rust agent or dApp. Wallet Core signs and derives addresses; it does not fetch balances or broadcast transactions.

Do not let Freqtrade and `twak watch` both execute real trades from the same signal without a single risk manager. The first hybrid version should emit recommendations from Freqtrade backtests and execute only in Trust Wallet dry-run automation.

Competition fit from the CoinMarketCap hackathon page:

- Build window: June 3-21, 2026; submission lock is June 21 at 12:00 UTC.
- Track 1 is an autonomous trading agent: read CMC signals, decide, and execute on BSC through Trust Wallet Agent Kit and BNB Chain tooling.
- Track 2 is a strategy-skill project: generate backtestable strategy specs from market data, without requiring live execution.
- At least one sponsor capability is required, and using CMC + Trust Wallet + BNB together is recommended by the organizers.

Recommendation: aim for Track 1 as the primary submission: an adaptive trading agent that uses CMC/TWAK/BNB data, detects current technical-event sensitivity, maps the pair to a strategy overlay, and executes through guarded TWAK flows. Track 2 becomes a natural secondary artifact: the strategy-skill engine that explains event reactions, pair sensitivities, and strategy selection.

## Deliverables

1. `user_data/configs/backtest/binanceus_spot_benchmark.json`: fixed benchmark config.
2. `scripts/download_benchmark_data.sh`, `scripts/list_loadable_strategies.sh`, `scripts/backtest_matrix.sh`, `scripts/hyperopt_matrix.sh`, and `scripts/rank_backtest_results.py`: runnable batch/ranking commands.
3. `user_data/hyperopts/risk_adjusted_hyperopt_loss.py`: custom hyperopt objective.
4. `reports/strategy_production_readiness.md`: production-readiness audit.
5. `reports/backtests/*.csv`: normalized result table.
6. `reports/strategy_rankings.md`: promote/improve/quarantine/discard decisions.
7. `docs/trust-wallet-agent.md`: `twak`, MCP, wallet, dry-run, and competition setup.
8. `docs/adaptive-agent-architecture.md`: OO domain model, LangGraph agent team, event-reaction dataset, strategy-router, and Track 1 execution loop.
