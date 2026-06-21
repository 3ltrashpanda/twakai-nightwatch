# TwakAI

An autonomous crypto trading agent you can leave running on its own, because the keys, the rules, and the kill switch never leave your machine.

TwakAI trades spot long only on BNB Chain. It maps how every coin reacts to its own support and resistance, scores each setup against millions of past reactions, asks two separate AI models for the call and acts only when they agree, then signs and sends the swap locally through the Trust Wallet command line. It runs without supervision inside hard limits it cannot rewrite, and it stops itself the moment a safety check fails.

Built for the BNB Hack AI Trading Agent Edition. Live window June 22 to 28, 2026.

## What makes it different

Most products that call themselves AI trading agents do one of two things. They hand your keys to a custodial service, or they wrap a single model call around a swap and hope. TwakAI is neither.

The originality lives in the stack underneath the AI, not in the AI call itself. Three ideas that usually live apart come together here:

1. A living map of where price actually reacts. For every coin, TwakAI builds a map of the price bands that matter, weighted by the volume traded there, how long price tends to sit there, and how many timeframes agree on it. Trades anchor their entries and stops to these bands instead of to round guesses.

2. Reaction memory split by market regime. Every event the system can name, an indicator firing, a zone breaking, a candle pattern forming, carries its own record of what happened next, mined from more than three million past reactions. The twist is that the same setup is scored separately for trending, ranging, and volatile markets. A pattern that looks like pure noise across all history can hide a real edge once you split it by regime. One measured example from our own data: BNB bb_squeeze shows a directional edge of essentially zero across all history, and a clear positive edge once you look at the trending regime alone.

3. Two AI brains that have to agree. Claude makes the primary call through a local session. Gemini independently reviews every entry. When both agree, conviction goes up. When they disagree, the trade is vetoed. If one provider has an outage, the other carries the load, so a single vendor going dark never blinds the agent.

## Reading price the way a trader does

A lot of systems fire an alert the instant a wick pokes a level. That is how you get chopped to pieces. TwakAI looks at the body of the candle, not the wick.

Before any long alert is allowed, the reaction candle has to show a real body in the right direction, with volume above its recent average, and it has to hold. A fast spike that pokes a level and closes weak is thrown out. A doji is thrown out. A bounce on thin volume is thrown out. The system also watches for momentum divergence into support, which is one of the higher quality reversal tells, and it can wait for the next candle to confirm before it commits. The result is fewer alerts, and the ones that survive are the ones worth taking.

## Built for the competition

Every competition rule is wired into the agent as a hard behavior, not a hope.

One trade per day, guaranteed. The competition asks for at least one trade every day. Because the quality filters make the agent picky, a quiet day with zero trades is a real risk. So if the agent reaches a cutoff late in the day with nothing executed, it relaxes its bar and takes the best setup it can find, always with a stop, so the daily requirement is never missed. The moment one trade lands, the strict filters come back on. It will not flood.

Spot long only, no shorts, no leverage. This is the conservative profile the rules ask for, and the one a self custodial owner would actually allow to run overnight.

Drawdown is protected, because drawdown is scored. A daily loss breaker stops opening new positions once the day is down past a set amount, while it keeps managing whatever is already open. On top of that sit caps on risk per trade, total exposure, open positions, and slippage, plus a cooldown after losses.

Self custody from end to end. Every transaction is signed locally by the Trust Wallet keystore using a password that lives only in your environment. It is never custodial, never in the repository, never in logs, never in a prompt. The router uses your local Claude session, so no model key is stored either.

A market wide safety check. The agent will not open new alt longs while Bitcoin is breaking down, unless the setup is exceptional. When the whole market is risk off, sitting on your hands is the trade.

## How a trade happens

The market data worker streams live candles and records how price reacts to each level. The scanner rebuilds the map of important bands and queues candidate setups. The dispatcher attaches each candidate to its reaction history and confluence score, runs it past the candle quality gates, then asks the two AI brains. If they clear it and every live gate is open, the agent quotes the swap, signs it locally, and sends it to PancakeSwap on BNB Chain. The stop is then watched on a reliable price feed, and the exit, the trailing stop, the partial profit, and any add to the position are all managed for you.

Paper trades run in parallel on a separate store, so the agent keeps learning without touching real money, and so paper activity never leaks into live decisions.

## Running it

You need Python 3.11 or newer, the twak command line, a local Claude session, and Docker for the signal services.

Start the control dashboard:

    bin/python scripts/run_control_dashboard.py --port 8787

Open http://localhost:8787 for the control deck: the decision graph, per coin reaction reports, the live signal loop, the autonomy dial, the risk panel, wallet and competition status, and the self custody vault.

The intelligence layer keeps its data in a single SQLite file at user_data/agent/market_structure.sqlite. The live position book runs on Postgres, kept apart from research so the two never bleed into each other. The running agent is a set of background workers (market data, scanner, dispatcher, watchdog, and a nightly recompute) plus a Docker stack for the signal pipeline that you turn on by profile.

## Safety

Self custody and the guardrails are the spine of the agent, not a setting.

Live execution needs three independent switches open at the same time: the emergency stop must be clear, live execution must be explicitly authorized, and the autonomy dial must be set to execute. If any one is closed, the agent stays in paper mode. There is no path to live money with any of the three shut.

On every live attempt the risk policy enforces caps on risk per trade, daily loss, drawdown (a soft operational stop plus a hard ceiling that cannot be edited), total exposure, open positions, slippage, and a minimum reserve kept in the wallet. A self healing watchdog restarts any service that dies and refreshes the login token, so the agent does not stall while you are away.

## What runs today

Live and working: the reaction map, the regime aware fingerprints over three million reactions, the candle body and volume and divergence gates, the confirmation candle, the router that runs two models with Gemini as backup and cross check, the dispatcher, the paper and live books, the full risk and self custody gate, the daily trade guarantee, the daily loss breaker, the Bitcoin regime veto, trade management with partial profit and trailing and scaling in, local signing through Trust Wallet, and the self healing watchdog.

On the roadmap: paid decision inputs through x402 with a value of information budget, and the agent identity and server surfaces.

Your keys, your rules, your kill switch.
