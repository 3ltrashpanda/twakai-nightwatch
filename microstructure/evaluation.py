from __future__ import annotations

import math
from statistics import fmean


def correlation(xs: list[float], ys: list[float]) -> float:
    if len(xs) != len(ys) or len(xs) < 2:
        return 0.0
    mean_x = fmean(xs)
    mean_y = fmean(ys)
    numerator = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    denominator = math.sqrt(
        sum((x - mean_x) ** 2 for x in xs)
        * sum((y - mean_y) ** 2 for y in ys)
    )
    return numerator / denominator if denominator else 0.0


def summarize_labels(labels: list[dict]) -> dict:
    if not labels:
        return {
            "samples": 0,
            "score_return_correlation": 0.0,
            "directional_accuracy": 0.0,
            "average_gross_edge_bps": 0.0,
            "average_crossing_edge_bps": 0.0,
        }
    scores = [float(row["pressure_score"]) for row in labels]
    returns = [float(row["forward_return_bps"]) for row in labels]
    directional = [
        (score > 0 and forward > 0) or (score < 0 and forward < 0)
        for score, forward in zip(scores, returns)
        if score != 0
    ]
    gross_edges = [
        (1 if score > 0 else -1 if score < 0 else 0) * forward
        for score, forward in zip(scores, returns)
    ]
    crossing_edges = [
        edge - float(row["average_spread_bps"])
        for edge, row in zip(gross_edges, labels)
    ]
    return {
        "samples": len(labels),
        "score_return_correlation": correlation(scores, returns),
        "directional_accuracy": (
            sum(directional) / len(directional) if directional else 0.0
        ),
        "average_gross_edge_bps": fmean(gross_edges),
        "average_crossing_edge_bps": fmean(crossing_edges),
    }
