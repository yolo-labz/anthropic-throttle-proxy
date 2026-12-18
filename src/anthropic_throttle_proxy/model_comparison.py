"""Cost/intelligence comparisons with explicit token mixes and unknown fields.

API list prices, user's marginal cash and AA benchmark task costs are distinct.
Pareto membership is evidence, not provider admission or a quality guarantee.
"""

from __future__ import annotations

import math


def _known(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def token_cost(task: dict, pricing: dict) -> float | None:
    incoming, outgoing = task.get("expected_input_tokens"), task.get("expected_output_tokens")
    hit, write = (
        task.get("expected_cache_hit_tokens", 0),
        task.get("expected_cache_write_tokens", 0),
    )
    if any(value is not None and not _known(value) for value in (incoming, outgoing, hit, write)):
        raise ValueError("invalid_token_estimate")
    if incoming is None or outgoing is None:
        return None
    if hit is None or write is None or hit + write > incoming:
        raise ValueError("invalid_cache_token_mix")
    counts = {
        "input": incoming - hit - write,
        "output": outgoing,
        "cache_hit": hit,
        "cache_write": write,
    }
    total = 0.0
    for field, count in counts.items():
        if count:
            rate = pricing.get(field)
            if not _known(rate):
                return None
            total += count * rate / 1_000_000
    return total


def quality_cost_frontier(rows: list[dict], cost_field: str) -> dict:
    """No unknown cost is zero; callers define one comparable cost population."""
    comparable = [
        row for row in rows if _known(row.get(cost_field)) and _known(row.get("intelligence"))
    ]
    known_ids = {row["identity"] for row in comparable}
    frontier, dominated = [], []
    for row in comparable:
        better = [
            other["identity"]
            for other in comparable
            if other["identity"] != row["identity"]
            and other["intelligence"] >= row["intelligence"]
            and other[cost_field] <= row[cost_field]
            and (other["intelligence"] > row["intelligence"] or other[cost_field] < row[cost_field])
        ]
        if better:
            dominated.append({"identity": row["identity"], "dominated_by": sorted(better)})
        else:
            frontier.append(row["identity"])
    return {
        "cost_field": cost_field,
        "frontier": sorted(frontier),
        "dominated": dominated,
        "unknown_cost_or_quality": sorted(
            row["identity"] for row in rows if row["identity"] not in known_ids
        ),
        "other_dimensions": "quota, latency, local outcomes and admission remain separate",
    }


def compare_snapshot(task: dict, snapshot: dict) -> dict:
    """Includes historical rows for comparison; never returns a dispatch choice."""
    rows = []
    for model in snapshot.get("models", []):
        effort = model.get("reasoning_setting")
        benchmark_cost = model.get("benchmark_cost") or {}
        rows.append(
            {
                "identity": f"{model['id']}:{effort}",
                "id": model["id"],
                "name": model.get("name"),
                "reasoning_setting": effort,
                "intelligence": model.get("intelligence"),
                "pricing_usd_per_million": model.get("pricing", {}),
                "api_list_task_cash_usd": token_cost(task, model.get("pricing", {})),
                "aa_benchmark_cost_per_task_usd": benchmark_cost.get("cost_per_task_usd")
                if effort
                else None,
                "comparison_only": model.get("comparison_only", False),
                "lifecycle": model.get("lifecycle"),
                "source": model.get("source", snapshot.get("source")),
            }
        )
    return {
        "schema": "model-price-intelligence-comparison/1",
        "methodology_version": snapshot.get("methodology_version"),
        "observed_at": snapshot.get("observed_at"),
        "coverage": snapshot.get("coverage"),
        "token_mix": {key: value for key, value in task.items() if key.startswith("expected_")},
        "rows": rows,
        "frontiers": {
            field: quality_cost_frontier(rows, field)
            for field in ("api_list_task_cash_usd", "aa_benchmark_cost_per_task_usd")
        },
        "admission": "comparison only; runtime identity, authorization and quota unproven",
        "scope": "published observations; unknown effort blocks routing; no task win-rate claim",
    }
