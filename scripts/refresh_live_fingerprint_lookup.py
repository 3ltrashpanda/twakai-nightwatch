#!/usr/bin/env python3
from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rebuild the compact lookup from persisted fingerprint rankings."
    )
    parser.add_argument(
        "--database",
        type=Path,
        default=Path("user_data/backtest_results/live_fingerprint_research.sqlite"),
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    with sqlite3.connect(args.database) as conn:
        conn.executescript(
            """
            DROP TABLE IF EXISTS live_fingerprint_lookup;
            CREATE TABLE live_fingerprint_lookup AS
            WITH ranked_strategies AS (
                SELECT *,
                    ROW_NUMBER() OVER (
                        PARTITION BY pair, timeframe
                        ORDER BY
                            CASE reaction_label
                                WHEN 'promote' THEN 0
                                WHEN 'watch' THEN 1
                                WHEN 'suppress' THEN 2
                                ELSE 3
                            END,
                            rank_score DESC
                    ) AS strategy_rank
                FROM strategy_reaction_rankings
            ),
            ranked_events AS (
                SELECT *,
                    ROW_NUMBER() OVER (
                        PARTITION BY pair, timeframe, event_name
                        ORDER BY
                            CASE reaction_label
                                WHEN 'promote' THEN 0
                                WHEN 'watch' THEN 1
                                WHEN 'suppress' THEN 2
                                ELSE 3
                            END,
                            rank_score DESC
                    ) AS event_rank
                FROM indicator_reaction_rankings
            ),
            event_lists AS (
                SELECT pair, timeframe, GROUP_CONCAT(event_name, ',') AS top_indicator_events
                FROM (
                    SELECT pair, timeframe, event_name,
                        ROW_NUMBER() OVER (
                            PARTITION BY pair, timeframe
                            ORDER BY
                                CASE reaction_label
                                    WHEN 'promote' THEN 0
                                    WHEN 'watch' THEN 1
                                    WHEN 'suppress' THEN 2
                                    ELSE 3
                                END,
                                rank_score DESC
                        ) AS event_position
                    FROM ranked_events
                    WHERE event_rank = 1
                )
                WHERE event_position <= 5
                GROUP BY pair, timeframe
            ),
            leader_lists AS (
                SELECT target_pair AS pair, timeframe,
                    GROUP_CONCAT(leader_pair, ',') AS top_leaders
                FROM (
                    SELECT *,
                        ROW_NUMBER() OVER (
                            PARTITION BY target_pair, timeframe
                            ORDER BY
                                CASE lead_label
                                    WHEN 'promote' THEN 0
                                    WHEN 'watch' THEN 1
                                    ELSE 2
                                END,
                                predictive_score DESC
                        ) AS leader_position
                    FROM pair_lead_lag_rankings
                    WHERE lead_label IN ('promote', 'watch')
                )
                WHERE leader_position <= 5
                GROUP BY target_pair, timeframe
            )
            SELECT
                strategy.pair,
                strategy.timeframe,
                strategy.strategy_name,
                strategy.reaction_label,
                strategy.rank_score,
                strategy.weighted_score,
                strategy.avg_winrate_12,
                strategy.total_occurrences,
                strategy.trend_regime,
                strategy.volatility_regime,
                strategy.volume_regime,
                strategy.cycle_phase,
                strategy.cycle_context,
                strategy.trending_identifier,
                strategy.regression_trend,
                strategy.harmonic_pattern,
                strategy.harmonic_context,
                events.top_indicator_events,
                leaders.top_leaders
            FROM ranked_strategies strategy
            LEFT JOIN event_lists events
                ON events.pair = strategy.pair
                AND events.timeframe = strategy.timeframe
            LEFT JOIN leader_lists leaders
                ON leaders.pair = strategy.pair
                AND leaders.timeframe = strategy.timeframe
            WHERE strategy.strategy_rank <= 3;
            """
        )
        conn.commit()
        count = conn.execute("SELECT COUNT(*) FROM live_fingerprint_lookup").fetchone()[0]
    print(f"lookup_rows: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
