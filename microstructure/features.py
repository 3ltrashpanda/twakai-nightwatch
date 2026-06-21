from __future__ import annotations

import math
from statistics import fmean, pstdev

from microstructure.models import BookSnapshot, MicrostructureWindow, TradePrint


def midpoint(book: BookSnapshot) -> float:
    return (book.bids[0][0] + book.asks[0][0]) / 2.0


def spread_bps(book: BookSnapshot) -> float:
    mid = midpoint(book)
    return (book.asks[0][0] - book.bids[0][0]) / mid * 10_000.0 if mid else 0.0


def weighted_book_imbalance(book: BookSnapshot, decay: float = 0.65) -> float:
    bid_depth = sum(
        (decay**level) * price * quantity
        for level, (price, quantity) in enumerate(book.bids)
    )
    ask_depth = sum(
        (decay**level) * price * quantity
        for level, (price, quantity) in enumerate(book.asks)
    )
    total = bid_depth + ask_depth
    return (bid_depth - ask_depth) / total if total else 0.0


def microprice(book: BookSnapshot) -> float:
    bid_price, bid_quantity = book.bids[0]
    ask_price, ask_quantity = book.asks[0]
    total = bid_quantity + ask_quantity
    if not total:
        return midpoint(book)
    return (ask_price * bid_quantity + bid_price * ask_quantity) / total


def microprice_edge_bps(book: BookSnapshot) -> float:
    mid = midpoint(book)
    return (microprice(book) - mid) / mid * 10_000.0 if mid else 0.0


def top_level_ofi(previous: BookSnapshot, current: BookSnapshot) -> float:
    previous_bid, previous_bid_size = previous.bids[0]
    current_bid, current_bid_size = current.bids[0]
    previous_ask, previous_ask_size = previous.asks[0]
    current_ask, current_ask_size = current.asks[0]
    bid_flow = (
        (current_bid_size if current_bid >= previous_bid else 0.0)
        - (previous_bid_size if current_bid <= previous_bid else 0.0)
    )
    ask_flow = (
        (current_ask_size if current_ask <= previous_ask else 0.0)
        - (previous_ask_size if current_ask >= previous_ask else 0.0)
    )
    return bid_flow - ask_flow


def trade_flow_imbalance(trades: list[TradePrint]) -> float:
    buy_notional = sum(trade.notional for trade in trades if trade.aggressor_sign > 0)
    sell_notional = sum(trade.notional for trade in trades if trade.aggressor_sign < 0)
    total = buy_notional + sell_notional
    return (buy_notional - sell_notional) / total if total else 0.0


def build_window(
    books: list[BookSnapshot],
    trades: list[TradePrint],
    *,
    signal_threshold: float = 0.30,
) -> MicrostructureWindow:
    if not books:
        raise ValueError("at least one book snapshot is required")
    mids = [midpoint(book) for book in books]
    log_returns = [
        math.log(current / previous)
        for previous, current in zip(mids, mids[1:])
        if previous > 0 and current > 0
    ]
    book_imbalances = [weighted_book_imbalance(book) for book in books]
    microprice_edges = [microprice_edge_bps(book) for book in books]
    spreads = [spread_bps(book) for book in books]
    ofi_values = [
        top_level_ofi(previous, current)
        for previous, current in zip(books, books[1:])
    ]
    average_depth = fmean(
        book.bids[0][1] + book.asks[0][1]
        for book in books
    )
    normalized_ofi = sum(ofi_values) / max(average_depth * max(len(ofi_values), 1), 1e-12)
    flow_imbalance = trade_flow_imbalance(trades)
    average_book_imbalance = fmean(book_imbalances)
    average_microprice_edge = fmean(microprice_edges)
    half_spread = max(fmean(spreads) / 2.0, 0.01)
    microprice_pressure = math.tanh(average_microprice_edge / half_spread)
    ofi_pressure = math.tanh(normalized_ofi)
    raw_pressure = (
        0.35 * average_book_imbalance
        + 0.25 * microprice_pressure
        + 0.25 * flow_imbalance
        + 0.15 * ofi_pressure
    )
    spread_quality = math.exp(-fmean(spreads) / 10.0)
    activity_quality = min(len(trades) / 10.0, 1.0)
    pressure_score = raw_pressure * spread_quality * (0.5 + 0.5 * activity_quality)
    component_signs = [
        1 if value > 0 else -1 if value < 0 else 0
        for value in (
            average_book_imbalance,
            microprice_pressure,
            flow_imbalance,
            ofi_pressure,
        )
    ]
    dominant_sign = 1 if pressure_score > 0 else -1 if pressure_score < 0 else 0
    persistence = (
        sum(sign == dominant_sign for sign in component_signs) / len(component_signs)
        if dominant_sign
        else 0.0
    )
    signal = "neutral"
    if persistence >= 0.75 and pressure_score >= signal_threshold:
        signal = "buy_pressure"
    elif persistence >= 0.75 and pressure_score <= -signal_threshold:
        signal = "sell_pressure"
    return MicrostructureWindow(
        pair=books[0].pair,
        started_at_ms=books[0].timestamp_ms,
        ended_at_ms=books[-1].timestamp_ms,
        samples=len(books),
        trades=len(trades),
        mid_return_bps=(mids[-1] / mids[0] - 1.0) * 10_000.0 if mids[0] else 0.0,
        realized_volatility_bps=pstdev(log_returns) * 10_000.0 if len(log_returns) > 1 else 0.0,
        average_spread_bps=fmean(spreads),
        average_book_imbalance=average_book_imbalance,
        average_microprice_edge_bps=average_microprice_edge,
        trade_flow_imbalance=flow_imbalance,
        order_flow_imbalance=normalized_ofi,
        pressure_score=pressure_score,
        persistence=persistence,
        signal=signal,
    )
