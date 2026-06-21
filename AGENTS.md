# Repository Guidelines

## Project Structure & Module Organization

This repository is a Freqtrade user-data workspace. The root contains `docker-compose.yml`, which runs the `freqtradeorg/freqtrade:stable` image and mounts `./user_data` into the container.

- `user_data/config.json`: bot configuration, exchange settings, API server settings, and dry-run/live behavior.
- `user_data/strategies/`: active strategy modules, including the paper-only
  `routed_event_strategy.py` execution bridge and its event overlays.
- `user_data/strategies/freqtrade-stuff/`: imported or experimental strategy references; keep production candidates in the top-level `strategies` directory.
- `user_data/hyperopts/`: custom hyperopt loss functions.
- `user_data/data/`, `backtest_results/`, `hyperopt_results/`, `plot/`, `logs/`, and `tradesv3.sqlite*`: generated runtime artifacts.
- `user_data/notebooks/`: exploratory analysis notebooks.

## Build, Test, and Development Commands

- `docker compose up -d`: start the paper bot using `RoutedEventStrategy`.
- `docker compose logs -f freqtrade`: follow bot logs.
- `docker compose run --rm freqtrade list-strategies --userdir /freqtrade/user_data`: verify strategy modules load.
- `docker compose run --rm freqtrade backtesting --config /freqtrade/user_data/config.json --strategy RoutedEventStrategy`: run a bounded strategy backtest.
- `docker compose run --rm freqtrade download-data --config /freqtrade/user_data/config.json --timeframe 5m`: fetch candle data for configured pairs.

Use `docker compose down` to stop the container without deleting local user data.

## Coding Style & Naming Conventions

Strategies are Python classes implementing Freqtrade `IStrategy`. Use 4-space indentation, descriptive indicator column names, and class names matching the strategy file where practical, for example `MyStrategy.py` containing `class MyStrategy(IStrategy)`. Keep required methods explicit: `populate_indicators`, `populate_entry_trend`, and `populate_exit_trend`. Prefer focused strategy files over editing bulk reference files in `freqtrade-stuff/`.

## Testing Guidelines

There is no standalone test framework in this workspace. Validate changes with Freqtrade commands before running a bot. At minimum, run `list-strategies` for import errors and a bounded `backtesting` run for strategy behavior. For hyperopt changes, test with a small epoch count before long searches.

## Commit & Pull Request Guidelines

Git history is not available in this mounted workspace, so no local commit convention can be inferred. Use concise imperative commit messages such as `Add proton strategy guardrails` or `Update Binance US dry-run config`. Pull requests should include the strategy/config changed, validation commands run, affected timeframe or exchange, and screenshots or result snippets for backtests when relevant.

## Security & Configuration Tips

Treat `user_data/config.json`, SQLite databases, logs, and result folders as sensitive runtime data. Do not expose API credentials, Telegram tokens, JWT secrets, trade databases, or live logs in reviews. Keep `dry_run` enabled unless the change is explicitly intended for live trading.
