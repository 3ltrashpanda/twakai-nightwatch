# TwakAI — Demo Video Outline

A shot-by-shot script for the founder to record. Target runtime **3–5 minutes**.
Each beat lists: **[Screen]** what's visible, **[Script]** what the founder says
(1–2 sentences), and **[Scores]** which rubric point it earns.

> Recording setup: dashboard running at **http://localhost:8787**
> (`bin/python scripts/run_control_dashboard.py --port 8787`). Have a terminal
> ready for `twak --help`, `twak wallet status --json`, and
> `twak compete status --json`. Keep `emergency_stop = true` for the whole
> recording — we demonstrate the *flow*, not a live broadcast.

---

## Full demo (3–5 min)

### Beat 1 — Hook (0:00–0:20)
- **[Screen]** TwakAI Control Deck landing on the neural **Decision graph**: coin
  nodes pulsing, edges firing as signals route.
- **[Script]** "This is TwakAI — a crypto trading agent autonomous enough to run
  while you sleep, and self-custody enough that you'd actually let it. Your keys,
  your rules, your kill switch — they never leave your machine."
- **[Scores]** Originality + relevance (10)

### Beat 2 — The problem (0:20–0:45)
- **[Screen]** Slow zoom on the autonomy dial (observe → pay → arm → execute) and
  the red emergency-stop control.
- **[Script]** "Today you either hand a custodial bot your keys, or run a black box
  you can't audit and can't stop. Neither is something a self-custody user should
  trust unattended. TwakAI fixes both: it signs locally, trades inside hard rules,
  and halts itself the instant a safety check fails."
- **[Scores]** Self-custody integrity (25), Autonomous + guardrails (20)

### Beat 3 — Cointopography: the map (0:45–1:15)
- **[Screen]** Click a coin node → coin modal showing **liquidity zones**
  (center / lower / upper bands, significance, confluence, dwell ratio).
- **[Script]** "First, TwakAI maps each coin's liquidity structure —
  *cointopography* — the price bands that actually matter, weighted by volume,
  dwell time, and multi-timeframe confluence. Every entry and stop anchors to this
  map, not to a guess."
- **[Scores]** Originality + relevance (10)

### Beat 4 — Fingerprints + regime: the hidden edge (1:15–2:00)
- **[Screen]** Same coin modal, scroll to the **fingerprint report**: composite
  score broken into intensity / consistency / sensitivity / recency / sufficiency,
  then the **regime edges** panel (all-regime vs in-trend).
- **[Script]** "Every setup is a *fingerprint* scored against three million
  historical reactions. The trick is regime conditioning: a squeeze signal can look
  flat — even slightly negative — across all markets, yet carry a real positive
  edge *only in a trend*. That hidden edge is invisible in aggregate, and it's
  exactly what we trade."
- **[Scores]** Originality + relevance (10)

### Beat 5 — The router decision (2:00–2:35)
- **[Screen]** The live signal loop panel: a `pending_signal` arriving →
  composite-score gate → router decision card (allowed_to_trade, direction, stop,
  take-profit, expected R, one-sentence reasoning).
- **[Script]** "A composite-score gate first throws out statistically-neutral
  setups. What survives goes to Claude — through my *local* OAuth session, no API
  key — which returns a strict JSON decision with a stop, a target, and a reason.
  If Claude's ever unavailable, a deterministic fallback keeps the agent safe and
  moving."
- **[Scores]** Autonomous + guardrails (20), Originality (10)

### Beat 6 — Live stack workflow (2:35–3:05)
X    - **[Screen]** Live Stacks page: signal → router → routing → outcome, with the
X      paper stack (SQLite) and live stack (Postgres) side by side; per-coin **health**
X      badge (healthy/degraded/quarantined).
- **[Script]** "The dispatcher routes every decision to a paper stack and a gated
  live stack, and a per-coin health verdict decides what we even act on. Nothing
  reaches live until I explicitly open the gate."
- **[Scores]** Autonomous + guardrails (20)

### Beat 7 — TWAK self-custody execution + guardrails (3:05–3:50)
- **[Screen]** Terminal: `twak --help` (show the surfaces), then
  `twak wallet status --json` and `twak compete status --json`. Cut back to the
  dashboard risk panel (drawdown caps, slippage, allowlist) and the
  `_assert_live_gate` conditions.
- **[Script]** "Execution is TWAK and only TWAK — local signing on BSC with a
  wallet password that never leaves my environment. And it's not one swap call:
  signing, autonomous mode, token-risk checks, competition registration, agent
  identity. Live execution needs three locks open at once — emergency stop off,
  authorization on, autonomy at execute — or it simply refuses."
- **[Scores]** TWAK integration depth (30), Self-custody integrity (25),
  Autonomous + guardrails (20)

### Beat 8 — x402 + autonomous angle (3:50–4:20)
- **[Screen]** The x402 journal / value-of-information panel: budget caps
  ($0.25/day, $0.05/call), a should-buy decision.
- **[Script]** "When the agent needs paid data or inference, it uses x402 micro-
  payments — but only when the value of that information actually exceeds its price
  and could change the trade. Every purchase is journaled, every dollar capped."
- **[Scores]** Native x402 usage (10), Autonomous + guardrails (20)

### Beat 9 — Close: originality + adoption (4:20–4:50)
- **[Screen]** Back to the Decision graph, then the self-custody **Vault** page.
- **[Script]** "Regime-aware reaction intelligence, an AI router, and true self-
  custody execution — that's an agent a real self-custody user would let run
  unattended. Your wallet, your rules, your Claude session. That's TwakAI."
- **[Scores]** Originality + relevance (10)

---

## 30-second teaser

- **(0:00–0:08)** Decision graph firing. *"TwakAI — an autonomous crypto agent you
  can actually leave running."*
- **(0:08–0:16)** Coin modal: liquidity zones + regime edge. *"It maps each coin's
  liquidity structure and trades hidden, regime-conditioned edges from three
  million reactions."*
- **(0:16–0:24)** Router decision card + `twak --help`. *"Claude makes the call
  through my local session; TWAK signs it locally on BSC."*
- **(0:24–0:30)** Emergency stop + risk panel. *"Self-custody, autonomous,
  inside hard guardrails. Your keys, your rules, your kill switch."*

---

## Must-capture screens

1. **Neural Decision graph** (`/`) — coin nodes + firing signal edges.
2. **Coin modal — liquidity zones** — center/lower/upper, significance, confluence.
3. **Coin modal — fingerprint report** — composite + the five sub-scores.
4. **Regime edges panel** — all-regime vs in-trend (the "hidden edge" story).
5. **Live signal loop** — pending_signal → composite gate → router decision card.
6. **Live Stacks page** (`/live_stacks.html`) — signal → router → routing → outcome,
   paper vs live, per-coin health badge.
7. **Risk panel + autonomy dial + emergency stop** — the guardrails.
8. **Terminal:** `twak --help`, `twak wallet status --json`,
   `twak compete status --json`.
9. **x402 journal / VoI panel** — budget caps + a should-buy decision.
10. **Vault page** (`/wallet.html`) — self-custody integrity.

---

## Recording notes

- Keep `emergency_stop = true` throughout — demonstrate the *flow* and the *gates*,
  never a live on-chain broadcast.
- Never show the wallet password, mnemonic, `.env`, or `.env.twak-addresses` on
  screen; prefer the `--json` status commands which redact credentials.
- If a live signal isn't firing during the take, narrate over the most recent
  decision card in the signal loop rather than waiting on the market.
- Be honest about status on camera: zone/fingerprint/router/guardrails are live;
  TWAK swap *execution* and the x402 paid-decision purchase are being finalized.
