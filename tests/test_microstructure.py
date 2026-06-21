from __future__ import annotations

import unittest

from microstructure.features import (
    build_window,
    microprice,
    top_level_ofi,
    weighted_book_imbalance,
)
from microstructure.evaluation import correlation, summarize_labels
from microstructure.models import BookSnapshot, TradePrint


def book(timestamp: int, bid_size: float, ask_size: float) -> BookSnapshot:
    return BookSnapshot(
        pair="BTC/USDT",
        timestamp_ms=timestamp,
        bids=((100.0, bid_size), (99.9, bid_size / 2)),
        asks=((100.2, ask_size), (100.3, ask_size / 2)),
    )


class MicrostructureTests(unittest.TestCase):
    def test_bid_heavy_book_moves_microprice_above_midpoint(self):
        snapshot = book(1, bid_size=10.0, ask_size=2.0)
        self.assertGreater(weighted_book_imbalance(snapshot), 0.0)
        self.assertGreater(microprice(snapshot), 100.1)

    def test_top_level_ofi_is_positive_when_bid_size_increases(self):
        self.assertGreater(top_level_ofi(book(1, 2.0, 2.0), book(2, 5.0, 2.0)), 0.0)

    def test_consistent_buy_pressure_generates_signal(self):
        books = [book(index, 10.0 + index, 1.0) for index in range(1, 6)]
        trades = [
            TradePrint("BTC/USDT", index, index, 100.2, 1.0, False)
            for index in range(1, 8)
        ]
        window = build_window(books, trades, signal_threshold=0.05)
        self.assertEqual(window.signal, "buy_pressure")
        self.assertGreater(window.pressure_score, 0.0)
        self.assertGreaterEqual(window.persistence, 0.75)

    def test_evaluation_penalizes_crossing_the_spread(self):
        labels = [
            {
                "pressure_score": 0.5,
                "forward_return_bps": 2.0,
                "average_spread_bps": 3.0,
            },
            {
                "pressure_score": -0.5,
                "forward_return_bps": -1.0,
                "average_spread_bps": 2.0,
            },
        ]
        summary = summarize_labels(labels)
        self.assertEqual(summary["directional_accuracy"], 1.0)
        self.assertLess(summary["average_crossing_edge_bps"], 0.0)
        self.assertGreater(correlation([1.0, 2.0], [2.0, 4.0]), 0.99)


if __name__ == "__main__":
    unittest.main()
