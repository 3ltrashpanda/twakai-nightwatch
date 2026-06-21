# TwakAI Track 1 Competition Task List

Target: CoinMarketCap Autonomous Trading Agents, Track 1.

- Canonical go-live plan:
  `docs/go-live-evaluation-roadmap-2026-06-09.md`
- Build and submission lock: June 21, 2026 at 12:00 UTC.
- Live trading window: June 22-28, 2026.
- Operational registration deadline: before June 22, 2026 at 00:00 UTC.
  - TWAK currently reports an on-chain deadline of June 25, but registration
    after the live window opens is not acceptable for this plan.
- Runtime remains paper-only until live execution is explicitly approved.

## Phase 1: Runtime Stability

Target: June 8-9.

- [x] Verify TWAK API authentication is configured.
- [x] Store the TWAK wallet password in the local keychain.
  - User-controlled command: `twak wallet keychain save --password <password>`
  - Do not place the password in repository files, shell history, logs, or chat.
- [x] Verify `twak wallet status --json` reports `keychainPassword: stored`.
- [x] Verify `twak compete status --json` and record registration state.
  - June 8 status: competition is open on BSC, participant address is visible,
    and `registered` is `false`.
- [ ] Register for the TWAK competition path.
  - Deferred by user on June 8. Do not register or perform an on-chain action
    without explicit authorization.
- [ ] Submit the same agent BSC address through DoraHacks.
- [x] Confirm the Freqtrade bridge rejects stale route snapshots.
- [x] Confirm the bridge rejects stale underlying market data.
- [x] Confirm stale confirmation snapshots are excluded from route scoring.
- [x] Add runtime health checks for route, market-data, and confirmation freshness.
- [x] Recreate the `event-router` and `confirmation-collector` containers from
  the current Compose definition.
- [x] Confirm the router uses `--fingerprint-dir` and
  `--live-candle-limit 5000`.
- [x] Confirm both signal services are healthy for two consecutive cycles.
  - First recreated cycle passed on June 8: 3 market pairs refreshed, 84 source
    observations, 20 normalized confirmations, and 0 provider failures.
  - Second bounded cycle passed on June 8 with the same 84 observations,
    20 normalized confirmations, 0 failures, and healthy route/market ages.

Acceptance:

- No entry is possible from a missing or stale route.
- A failed market-data refresh can use local candles only while those candles
  remain within the configured age limit.
- Signal service health reports the exact stale artifact and age.
- TWAK status is known without exposing credentials.

## Phase 2: CMC Signal And Trade Intent

Target: June 9-12.

- [x] Add a CoinMarketCap provider behind the existing confirmation interface.
  - Live CMC market collection is enabled through `CMC_API_KEY`.
  - The plan-restricted CMC trending sub-endpoint is disabled; Trust Wallet and
    CoinGecko provide backup trend context while CoinPaprika provides no-key
    market context.
- [x] Normalize CMC market, trend, and sentiment observations.
- [x] Keep CMC inputs bounded: they may rank, veto, or reduce risk, but cannot
  create an entry without price-action evidence.
- [x] Map the initial BTC, ETH, and AAVE symbols to BSC contracts and existing
  TWAK asset identifiers.
- [x] Define and persist a structured `TradeIntent` containing pair, side,
  route, score, evidence, risk limits, BSC asset, and requested notional.
- [x] Add provider-isolation, bounded-routing, risk-veto, mapping, and
  stale-data tests.
- [x] Add a CMC API key and complete a live CMC source smoke test.
  - One-pair smoke produced CMC, CoinPaprika, Binance.US, Trust Wallet, BTC
    regime, and stablecoin-flow observations with zero failures.
- [x] Add CoinGecko as an optional keyed backup for market and trending
  confirmation.
  - One-pair smoke produced CoinGecko market and trending observations.
- [x] Verify `coinpaprika-cli` as an operator/debug tool while keeping the
  production collector on the free CoinPaprika HTTP API.
- [x] Install MCP boundaries for CMC Agent Hub, TWAK, and BNB Chain.
  - TWAK MCP is local through `twak serve --auto-lock 30`.
  - BNB MCP is keyless with transfer confirmation enabled.
  - CMC MCP is configured and awaits browser OAuth authorization.
- [x] Enforce the competition token allowlist before intent creation.
  - BTC remains a regime/research asset but is not eligible for competition
    trade intents.
  - The organizer-supplied list contains 149 entries and 147 unique normalized
    symbols. `SLX` appears twice, and `USDf`/`USDF` is the same symbol after
    case-insensitive normalization.
- [x] Add a natural-language strategy-policy input that compiles to a
  constrained, versioned policy object.
  - The compiler accepts only explicit promote/improve/quarantine/discard
    directives for known event strategies, defaults unspecified strategies to
    quarantine, and emits a stable policy ID.
- [ ] Use CMC Agent Hub MCP tools for technical analysis, derivatives, global
  metrics, Fear and Greed, narratives, macro events, and news enrichment.
- [ ] Use CMC technical analysis to seed current support/resistance candidates
  for every competition token.
  - Resolve and persist the stable CMC asset ID before requesting technical
    analysis.
  - Store pivot, Fibonacci, moving-average, RSI, and MACD snapshots with source
    and ingestion timestamps.
  - Treat CMC levels as structural candidates or confirmation, never as
    sufficient evidence for execution by themselves.
- [x] Establish the fail-closed CMC + Trust Wallet canonical asset registry.
  - Resolve all 147 competition symbols without silently choosing ambiguous
    symbol matches.
  - Current coverage: 103 unique CMC IDs, 66 verified Trust Wallet assets, and
    47 verified BSC contracts. Fifty identities remain ambiguous and one Trust
    Wallet query is provider-blocked.
  - Archive changed per-asset registry states in research Postgres and expose
    the sponsor proof chain in Strategy Lab.
  - Keep TWAK execution eligibility at zero until a verified PancakeSwap pool
    completes the identity chain.
- [ ] Complete Trust Wallet safety and quote enrichment for verified assets.
  - Map every eligible symbol to a verified BSC contract and Trust Wallet asset
    ID.
  - Persist current price, market/liquidity metadata, swap support, quote
    availability, and token-security results.
- [ ] Build a PancakeSwap/BSC historical market-data provider.
  - Discover the approved liquid pool for each verified contract.
  - Backfill swap events and construct normalized `5m`, `1h`, `4h`, `1d`, and
    `1w` OHLCV candles with liquidity and provenance fields.
  - Reject ambiguous contracts, unsupported pools, stale pools, and history
    below the minimum liquidity or observation threshold.
- [ ] Persist CMC and Trust Wallet snapshots into point-in-time history.
  - Join snapshots to candles only when `observed_at <= candle_timestamp` and
    `ingested_at <= replay_time`.
  - Use accumulated snapshots to measure future reactions, source reliability,
    and the incremental value of sponsor intelligence without lookahead.
  - [x] Continuously archive CMC scanner and multi-timeframe key-level states in
    the Docker research Postgres database.
    - The ingester stores only changed per-pair states, ignores timestamp-only
      changes, and records separate observed and ingestion timestamps.
    - Postgres and ingestion containers are healthy under the `signals` and
      `research` profiles.
  - [x] Archive canonical per-asset identity registry changes in research
    Postgres.
  - [ ] Add raw Trust Wallet asset/security/quote snapshots and CMC Agent Hub
    technical-analysis payloads to the same point-in-time schema.

Acceptance:

- The demonstration can show CMC input changing a route score or veto.
- Every intent is reproducible from persisted inputs.
- Missing CMC data fails safely without stopping the local price-action router.

Implementation validation:

- 35 tests pass in the Freqtrade container.
- 39 tests pass in the Freqtrade container after adding the fallback providers.
- 83 tests pass in the Freqtrade container after the June 9 Gate 0 risk-policy
  update.
  - Existing control state migrated to a 10% operational drawdown stop without
    changing observe mode, emergency-stop state, or live authorization.
  - The event-router health check reported healthy with no current failures.
- 86 tests pass after the Strategy Lab storage and deletion update.
  - The recursive catalog currently exposes 355 strategy reports from 123 ZIP
    artifacts across six result collections, 18 strategies, and 20 pairs.
  - New web-launched jobs and results use dated directories.
  - The previous backtest-job background-thread cleanup race no longer appears.
- 90 tests pass after adding Strategy Lab log viewing and job cancellation.
  - Log reads are constrained to validated job log paths and return at most the
    latest 128 KiB.
  - Only a running process owned by the current dashboard instance can be
    cancelled; completion persists a distinct `cancelled` state.
- 93 tests pass after adding Postgres-backed point-in-time signal ingestion.
  - Initial Postgres coverage contains all 147 CMC scanner entities and 155
    tracked key-level entities.
  - Strategy Lab displays the database backend, row counts, latest cycle,
    inserted changes, and failures.
- The scheduled router writes `trade_intents.jsonl` and `trade_intents.md`.
- The current snapshot contains zero intents because it contains zero enabled
  routes; no synthetic trade was created to force demonstration output.

## Phase 3: TWAK Preview Routing And Risk

Target: June 12-15.

- [ ] Add a TWAK quote/preview adapter before any execution adapter.
- [ ] Route eligible intents to BSC/PancakeSwap-compatible assets.
- [ ] Make TWAK the sole signing and transaction-processing layer.
- [ ] Add TWAK autonomous mode through `twak serve --watch` only after paper
  acceptance and explicit live authorization.
- [x] Add the Night Watch autonomy dial and local operator dashboard.
  - Observe/pay/arm/execute states are persisted and server-enforced.
  - Arm and execute are blocked by the emergency stop; execute also requires
    an out-of-band live authorization flag.
- [x] Add the Night Watch Codex natural-language operations console.
  - Reuses the host Codex CLI's existing ChatGPT OAuth sign-in; no OAuth token
    is sent to or stored by the browser.
  - Each request is ephemeral, read-only, and receives a redacted operational
    snapshot rather than repository credentials or arbitrary files.
- [x] Add skill detail modals and portable HTTPS skill manifests.
  - Every registered skill has a read-only manifest URL.
  - Remote imports accept only schema-versioned JSON for an already discovered
    strategy and reject redirects, private networks, oversized responses, and
    executable code.
- [ ] Centralize max notional, slippage, liquidity, spread, token-risk,
  cooldown, one-open-intent, and daily-loss controls.
- [x] Enforce a 10% operational drawdown kill switch beneath an immutable 15%
  project ceiling.
  - The operational stop is dashboard-adjustable only within the 1-15% range.
  - Projected drawdown and strategy-stop validation enforce the lower active
    limit, while the 15% ceiling is not exposed as an editable risk setting.
- [ ] Enforce eligible-token contracts and retain non-zero deployed capital
  above the $1 hourly scoring floor.
- [ ] Add a daily qualification controller: at least one qualifying trade per
  UTC day and seven total, without bypassing risk limits to force a bad trade.
- [ ] Add an emergency stop and explicit paper/live mode boundary.
- [ ] Prevent simultaneous Freqtrade and TWAK live execution.
- [ ] Persist quote, preview, rejection, and execution responses.
- [ ] Add bounded TWAK x402 payment support with per-call and daily spend caps.
- [x] Add the agent salary ledger and x402/execution budget model.
  - Default salary is $1/day with a $0.25 x402 daily cap and $0.05 per-call cap.
- [ ] Use CMC x402 for a real paid decision input and journal the quote,
  authorization, returned data, and consumed route decision.
- [ ] Add value-of-information gating so x402 is purchased only when expected
  decision value exceeds price and the purchase can change a route or veto.

Acceptance:

- A paper intent reaches TWAK preview with no transaction broadcast.
- Every rejected intent has one machine-readable reason.
- Live execution remains impossible without an explicit configuration change.
- No execution key or signing authority exists in BNB MCP, CMC MCP, prompts,
  logs, or repository files.

## Phase 4: Evidence And Strategy Lock

Target: June 15-18.

- [x] Add 24/7 rolling-range breakout and failed-breakdown reclaim events.
  - The range uses the prior 24 completed 5-minute candles and excludes the
    current candle to prevent lookahead.
  - Raw and filtered upside breakout variants remain disabled after negative
    BTC/ETH/AAVE evidence. ETH failed-breakdown reclaim remains a quarantined
    paper candidate.
- [x] Add continuous multi-timeframe support/resistance level books.
  - Scans every competition pair and explicitly records missing candle
    coverage instead of treating unavailable data as a neutral signal.
  - Uses completed `5m` and `1h` candles and derives completed `4h`, `1d`, and
    `1w` candles without lookahead. One-minute levels are intentionally
    excluded as noise.
  - Significance is explicitly weighted toward `1w`, `1d`, and `4h`; `5m`
    exists for confirmation timing rather than structural importance.
  - Clusters nearby reactions into volatility-aware zones and ranks them by
    reaction count, timeframe importance, recency, and confluence.
  - Classifies support bounces, resistance rejections, breakouts, and
    highest-conviction breakout retests.
  - Routed spot entries require a fresh bullish level confirmation; the level
    engine cannot create a trade without independent price-action routing.
  - Current June 9 coverage: all 147 competition symbols are tracked, 12 have
    eligible local OHLCV coverage, and 135 are explicitly unavailable. Add a
    BSC/CMC-compatible historical OHLCV source for symbols unsupported by
    Binance.US before claiming complete competition-universe evaluation.
- [ ] Promote `EventLevelReclaim` as the primary eligible overlay.
- [ ] Keep `EventMeanReversion` research-only.
- [ ] Keep `EventMomentumBreakout` as a rare, under-sampled probe.
- [ ] Block `EventTrendPullback`, `EventVolatilitySqueeze`, and
  `EventLiquidityImpulse` from execution pending new evidence.
- [ ] Use 1-second/30-second microstructure only as timing or veto evidence.
- [ ] Run point-in-time replay without lookahead leakage.
- [ ] Run a continuous paper journal with trade and no-trade decisions.
- [x] Add TWAK-signed heartbeat proof containing route freshness, autonomy,
  salary spending, and kill-switch state.
- [ ] Report realized/unrealized P/L, drawdown, exposure, route coverage, and
  abstention rate.
- [ ] Add an immutable decision passport and visual flight recorder spanning
  CMC evidence, skill votes, route, risk, TWAK, BSC receipt, and resulting P/L.
- [ ] Add a counterfactual shadow jury that measures each sponsor source and
  skill's marginal contribution without creating additional live trades.
- [ ] Add signed proof-of-restraint records for abstentions and risk refusals,
  including prevented notional and the eventual market outcome.
- [ ] Add chaos and recovery tests for stale providers, worker restarts,
  delayed receipts, and duplicate-execution prevention.
- [ ] Track UTC daily qualifying trade count and hourly portfolio value.
- [ ] Apply simulated transaction costs to paper/replay evidence.
- [ ] Validate a held-out competition-style week with daily trade and
  drawdown gates.
- [ ] Add BNB Agent SDK `bnbagent==0.3.4` to the custom agent image.
- [ ] Generate an ERC-8004-compatible identity/discovery profile.
- [ ] Evaluate ERC-8004 registration on BSC testnet; do not register on-chain
  without explicit authorization.

Acceptance:

- Strategy eligibility is encoded and tested, not manually interpreted.
- The evidence report can reconstruct every decision.
- Negative or insufficient expectancy causes abstention.

## Phase 5: Submission And Live Window

Target: June 18-21; live window June 22-28.

- [ ] Demonstrate natural-language strategy -> CMC MCP -> fingerprint -> route
  -> risk -> TWAK preview/local signing -> BSC receipt verification.
- [ ] Satisfy every implementation and evidence gate in
  `docs/twakai-award-evidence.md`; do not claim partial items as complete.
- [ ] Demonstrate TWAK through more than one surface: MCP, autonomous watcher,
  local signing/processing, token risk, and x402.
- [ ] Demonstrate BNB MCP receipt/gas/contract verification and BNB Agent SDK
  identity/discovery integration.
- [ ] Prepare architecture, setup, safety, and recovery documentation.
- [ ] Prepare a concise demonstration video and evidence dashboard.
- [ ] Verify on-chain competition registration and DoraHacks address submission.
- [ ] Include BSC transaction hashes or contract proof in the demo.
- [ ] Publish a reproducible public repository or complete setup instructions.
- [ ] Confirm no token launch, fundraising, liquidity opening, or airdrop
  promotion occurs before results are announced.
- [ ] Freeze competition code by June 20.
- [ ] Submit before June 21, 2026 at 12:00 UTC.
- [ ] Run the June 22-28 window with monitoring, daily reports, and kill switch.

Acceptance:

- A reviewer can run the paper demonstration from documented commands.
- Sponsor integrations are visible and meaningful.
- Failure handling and risk limits are demonstrated alongside successful flow.
- TWAK is indispensable to the execution loop rather than a single swap call.
- x402 usage is substantive and tied to a recorded trading decision.
