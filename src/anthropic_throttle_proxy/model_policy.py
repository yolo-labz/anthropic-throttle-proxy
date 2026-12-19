"""Pure task-aware model decisions shared by ingress and native Pi adapters.

This module performs no I/O, provider request, model change, or task dispatch.
It joins explicit benchmark identities, applies live eligibility and quality
floors, then minimizes expected cash/time. A separate dispatch gate rechecks
the same policy against fresh evidence. Retired models never become fallbacks.
"""

from __future__ import annotations

import math
import re
from copy import deepcopy
from typing import Any

from .aa_catalog import SnapshotError, digest, epoch, validate_snapshot
from .model_comparison import quality_cost_frontier, token_cost

MODEL_RETIREMENT_CATALOG = {
    "schema": "model-retirement-catalog/1",
    "version": "2026-12-13.3",
    "retired_exact_ids": ["gpt-6.2-astra", "muse-ember"],
    "retired_basename_patterns": [r"^glm-5\.3(?:$|[-:])", r"^muse-ember(?:$|:)"],
    "preferred_runtime_candidates": [
        {"provider": "zai", "model": "glm-5.4", "effort": "high"},
        {"provider": "codex-subscription", "model": "gpt-6.2-sol", "effort": "high"},
    ],
    "current_runtime_candidates": [
        {"provider": "zai", "model": "glm-5.4", "effort": "high"},
        {"provider": "codex-subscription", "model": "gpt-6.2-sol", "effort": "high"},
        {"provider": "codex-subscription", "model": "gpt-6.3-astra", "effort": "high"},
    ],
    "requirements": {
        "fresh_admission": True,
        "verified_currentness": True,
        "registered_runtime": True,
        "no_retired_fallback": True,
    },
    "evidence": {
        "glm_5_3": "Explicit user retirement of the whole 5.3 family on 2026-12-13",
        "gpt_6_2_astra": "https://artificialanalysis.ai/models/gpt-6-2-astra",
        "gpt_6_3_astra": "https://artificialanalysis.ai/models/gpt-6-3-astra",
        "muse_ember": "https://artificialanalysis.ai/models/muse-ember",
    },
}
RETIRED_MODEL_IDS = frozenset(MODEL_RETIREMENT_CATALOG["retired_exact_ids"])


def retirement_catalog() -> dict:
    """Export one reviewed authority for Python, native JS and Nix consumers."""
    catalog = deepcopy(MODEL_RETIREMENT_CATALOG)
    catalog["catalog_sha256"] = digest(MODEL_RETIREMENT_CATALOG)
    return catalog


def _role_profile(floor: float, objective: str = "cost") -> dict:
    return {
        "quality_retention": 0.0,
        "min_intelligence": floor,
        "objective": objective,
        "preferred_identities": [],
    }


PROFILES = {
    "docs_research": _role_profile(36),
    "log_format": _role_profile(36),
    "bounded_edit": _role_profile(50),
    "multi_file": _role_profile(50),
    "critical": _role_profile(60),
    "general": {
        "quality_retention": 0.95,
        "min_intelligence": 0,
        "objective": "cost",
        "preferred_identities": [],
    },
}
DEFAULTS = {
    "snapshot_max_age_seconds": 86400,
    "quota_max_age_seconds": 1800,
    "binding_max_age_seconds": 30 * 86400,
    "lifecycle_max_age_seconds": 7 * 86400,
    "local_evidence_max_age_seconds": 7 * 86400,
    "decision_max_age_seconds": 60,
    "min_local_attempts": 30,
    "minimum_dwell_seconds": 300,
    "hysteresis_min_improvement": 0.10,
    "allow_unknown_cash": False,
    "allow_unknown_latency": True,
    "reviewed_methodology_versions": ["5.0", "5.0.2", "5.1"],
    # Points added to a role floor on that index version. The floors were set on the
    # v5.0.x scale; v5.1 reads nine exact model/effort rows 3 to 5 points lower.
    "methodology_floor_offsets": {"5.1": -3},
    "allocation_policy_source": "user-approved task and quota reserve policy 2026-12-13",
    "quota_reserve": {
        "provider": "codex-subscription",
        "used_fraction_threshold": 0.8,
        "restricted_task_kinds": ["docs_research", "log_format"],
    },
}


def identity(candidate: dict) -> str:
    provider, model, effort = (candidate.get(key, "") for key in ("provider", "model", "effort"))
    return f"{provider}/{model}:{effort}"


def is_retired_model(model: str, additional: list[str] | None = None) -> bool:
    """Explicit retired family/version, including catalog provider decorations.

    GLM 5.3's whole family was retired by the user, including Flash/Highspeed/
    OpenRouter variants. The separator boundary deliberately does not match 5.30.
    Other families are retired only by exact identifiers or verified lifecycle.
    """
    value = str(model).lower()
    basename = value.rsplit("/", 1)[-1]
    retired = RETIRED_MODEL_IDS | {str(m).lower() for m in (additional or [])}
    return (
        value in retired
        or basename in retired
        or any(
            re.match(pattern, basename)
            for pattern in MODEL_RETIREMENT_CATALOG["retired_basename_patterns"]
        )
    )


def _finite(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _fresh(value: Any, now: float, age: float) -> bool:
    try:
        delta = now - epoch(value)
        return -60 <= delta <= age
    except SnapshotError:
        return False


def quota_pressure(quota: dict) -> float | None:
    """Most-constrained observed window; this is not a task token-cost estimate."""
    if "used_fraction" in quota:
        value = quota["used_fraction"]
        return value if _finite(value) and value <= 1 else None
    meters = quota.get("meters")
    if not isinstance(meters, list):
        return None
    percentages = [meter.get("usedPercent") for meter in meters if isinstance(meter, dict)]
    values = [value / 100 for value in percentages if _finite(value) and value <= 100]
    return max(values) if values else None


def _policy(task: dict, policy: dict | None) -> dict:
    kind = task.get("kind")
    if kind not in PROFILES:
        raise ValueError("unknown_task_kind")
    merged = {**DEFAULTS, **PROFILES[kind], **(policy or {})}
    profile = (policy or {}).get("profiles", {}).get(kind, {})
    merged.update(profile)
    if not _finite(merged.get("quality_retention")) or not 0 <= merged["quality_retention"] <= 1:
        raise ValueError("invalid_quality_retention")
    if merged.get("objective") not in {"cost", "latency", "quality"}:
        raise ValueError("invalid_objective")
    if not _finite(merged.get("min_intelligence")):
        raise ValueError("invalid_min_intelligence")
    offsets = merged.get("methodology_floor_offsets") or {}
    if not isinstance(offsets, dict) or not all(
        type(value) in (int, float) and math.isfinite(value) for value in offsets.values()
    ):
        raise ValueError("invalid_methodology_floor_offsets")
    reserve = merged.get("quota_reserve") or {}
    if reserve and (
        not _finite(reserve.get("used_fraction_threshold"))
        or reserve["used_fraction_threshold"] > 1
    ):
        raise ValueError("invalid_quota_reserve_threshold")
    return merged


def _benchmark(candidate: dict, snapshot: dict) -> dict | None:
    binding = candidate.get("benchmark") or {}
    matches = [
        row
        for row in snapshot.get("models", [])
        if row.get("id") == binding.get("id")
        and row.get("reasoning_setting") == binding.get("reasoning_setting")
    ]
    return matches[0] if len(matches) == 1 else None


def eligibility_reasons(
    task: dict,
    candidate: dict,
    snapshot: dict,
    *,
    now: float,
    policy: dict | None = None,
) -> list[str]:
    """Hard gates common to recommendation and dispatch; never mutate a route."""
    settings = _policy(task, policy)
    reasons = []
    if not all(
        isinstance(candidate.get(k), str) and candidate[k] for k in ("provider", "model", "effort")
    ):
        reasons.append("runtime_identity_missing")
    if is_retired_model(candidate.get("model", ""), settings.get("retired_model_ids", [])):
        reasons.append("model_retired")
    lifecycle = candidate.get("lifecycle") or {}
    lifecycle_status = lifecycle.get("status") if isinstance(lifecycle, dict) else lifecycle
    if (
        candidate.get("deprecated") is True
        or candidate.get("superseded") is True
        or lifecycle_status in {"retired", "deprecated", "superseded"}
    ):
        reasons.append("catalog_not_current")
    if (
        not isinstance(lifecycle, dict)
        or lifecycle_status != "current"
        or lifecycle.get("verified") is not True
        or not (lifecycle.get("source") or {}).get("sha256")
        or not _fresh(lifecycle.get("observed_at"), now, settings["lifecycle_max_age_seconds"])
    ):
        reasons.append("catalog_currentness_unverified")
    if candidate.get("authorized") is not True:
        reasons.append("not_authorized")
    if candidate.get("identity_verified") is not True:
        reasons.append("runtime_identity_unverified")
    if candidate.get("registered") is not True:
        reasons.append("runtime_registration_unverified")
    quota = candidate.get("quota") or {}
    if quota.get("status") != "ok":
        reasons.append("quota_" + str(quota.get("status", "unknown")))
    if not _fresh(quota.get("observed_at"), now, settings["quota_max_age_seconds"]):
        reasons.append("quota_stale_or_unknown")
    try:
        if epoch(quota.get("expires_at")) <= now:
            reasons.append("quota_observation_expired")
    except SnapshotError:
        reasons.append("quota_expiry_unknown")
    if _finite(quota.get("remaining")) and quota["remaining"] == 0:
        reasons.append("quota_exhausted")
    pressure = quota_pressure(quota)
    if pressure == 1:
        reasons.append("quota_exhausted")
    reserve = settings.get("quota_reserve") or {}
    if candidate.get("provider") == reserve.get("provider") and task["kind"] in reserve.get(
        "restricted_task_kinds", []
    ):
        if pressure is None:
            reasons.append("quota_reserve_pressure_unknown")
        elif pressure >= reserve["used_fraction_threshold"]:
            reasons.append("quota_reserved_for_complex_tasks")
    required = set(task.get("required_capabilities", []))
    if not required.issubset(set(candidate.get("capabilities", []))):
        reasons.append("capability_missing")
    context = task.get("context_tokens", 0)
    window = candidate.get("context_window")
    if not _finite(context) or not _finite(window) or window < context:
        reasons.append("context_unavailable")
    if task.get("privacy", "public") not in candidate.get("privacy_classes", ["public"]):
        reasons.append("privacy_not_authorized")
    binding = candidate.get("benchmark") or {}
    if binding.get("verified") is not True or not binding.get("source"):
        reasons.append("benchmark_binding_unverified")
    if not _fresh(binding.get("observed_at"), now, settings["binding_max_age_seconds"]):
        reasons.append("benchmark_binding_stale_or_unknown")
    # A native high setting and a public Max benchmark are different variants.
    # The API exposes no effort, so an unknown setting cannot certify either.
    if not binding.get("reasoning_setting"):
        reasons.append("benchmark_reasoning_unknown")
    elif binding["reasoning_setting"] != candidate.get("effort"):
        reasons.append("benchmark_reasoning_mismatch")
    if not _fresh(snapshot.get("observed_at"), now, settings["snapshot_max_age_seconds"]):
        reasons.append("benchmark_snapshot_stale_or_unknown")
    if snapshot.get("methodology_version") not in settings["reviewed_methodology_versions"]:
        reasons.append("benchmark_methodology_unreviewed")
    refresh_status = snapshot.get("refresh_status")
    if refresh_status is not None and (
        not isinstance(refresh_status, dict) or refresh_status.get("state") != "ok"
    ):
        reasons.append("benchmark_refresh_failed")
    model = _benchmark(candidate, snapshot)
    if model is None:
        reasons.append("benchmark_exact_identity_missing")
    else:
        if model.get("comparison_only") is True:
            reasons.append("benchmark_comparison_only")
        if not _finite(model.get("intelligence")):
            reasons.append("intelligence_unknown")
        model_lifecycle = model.get("lifecycle")
        model_status = (
            model_lifecycle.get("status") if isinstance(model_lifecycle, dict) else model_lifecycle
        )
        if (
            model.get("deprecated") is True
            or model.get("superseded") is True
            or model_status in {"retired", "deprecated", "superseded"}
        ):
            reasons.append("benchmark_catalog_not_current")
        for metric, floor in task.get("capability_floors", {}).items():
            score = model.get("capabilities", {}).get(metric)
            if not _finite(floor) or not _finite(score) or score < floor:
                reasons.append("capability_quality_floor:" + metric)
    return list(dict.fromkeys(reasons))


def _local_quality(task: dict, candidate: dict, now: float, settings: dict) -> dict | None:
    quality = candidate.get("local_quality") or {}
    source = quality.get("source") or {}
    if (
        quality.get("verified") is not True
        or quality.get("identity") != identity(candidate)
        or quality.get("task_kind") != task.get("kind")
        or not task.get("harness_version")
        or quality.get("harness_version") != task["harness_version"]
        or not source.get("path")
        or not source.get("sha256")
        or not _fresh(quality.get("observed_at"), now, settings["local_evidence_max_age_seconds"])
        or type(quality.get("attempts")) is not int
        or quality["attempts"] < settings["min_local_attempts"]
        or not _finite(quality.get("posterior_mean"))
        or not 0 < quality["posterior_mean"] <= 1
        or not _finite(quality.get("posterior_lower_95"))
        or not 0 <= quality["posterior_lower_95"] <= quality["posterior_mean"]
    ):
        return None
    return quality


def _estimates(task: dict, candidate: dict, model: dict, now: float, settings: dict) -> dict:
    tin, tout = task.get("expected_input_tokens"), task.get("expected_output_tokens")
    if any(value is not None and not _finite(value) for value in (tin, tout)):
        raise ValueError("invalid_token_estimate")
    tokens_known = _finite(tin) and _finite(tout)
    cost = candidate.get("cost") or {}
    rates = (
        cost.get("marginal_cash_usd_per_mtok_input"),
        cost.get("marginal_cash_usd_per_mtok_output"),
    )
    cash = None
    if (
        cost.get("kind") in {"subscription", "api"}
        and cost.get("source")
        and all(_finite(v) for v in rates)
    ):
        if rates == (0, 0):
            cash = 0.0
        elif tokens_known:
            cash = token_cost(
                task,
                {
                    "input": rates[0],
                    "output": rates[1],
                    "cache_hit": cost.get("marginal_cash_usd_per_mtok_cache_hit"),
                    "cache_write": cost.get("marginal_cash_usd_per_mtok_cache_write"),
                },
            )
    quota_units = None
    quota = candidate.get("quota") or {}
    quota_rates = (
        cost.get("quota_units_per_input_token"),
        cost.get("quota_units_per_output_token"),
    )
    if (
        tokens_known
        and cost.get("quota_unit")
        and cost["quota_unit"] == quota.get("unit")
        and all(_finite(v) for v in quota_rates)
    ):
        quota_units = tin * quota_rates[0] + tout * quota_rates[1]
    performance = model.get("performance") or {}
    # AA v3 throughput includes startup/reasoning behavior. Dividing this
    # task's answer tokens by that rate and adding TTFA would double-count
    # timing and mix incompatible token populations. Preserve the indicators;
    # a task-duration estimate needs a directly comparable local measurement.
    seconds = None
    latency_basis = "unknown"
    local = candidate.get("observed_performance") or {}
    if (
        local.get("verified") is True
        and local.get("identity") == identity(candidate)
        and local.get("task_kind") == task["kind"]
        and task.get("harness_version")
        and local.get("harness_version") == task["harness_version"]
        and (local.get("source") or {}).get("sha256")
        and _fresh(local.get("observed_at"), now, settings["local_evidence_max_age_seconds"])
        and _finite(local.get("latency_seconds"))
    ):
        seconds = local["latency_seconds"]
        latency_basis = "verified_local_task_harness"
    quality = _local_quality(task, candidate, now, settings)
    probability = quality["posterior_mean"] if quality else None
    return {
        "marginal_cash_usd": cash,
        "quota_units": quota_units,
        "quota_unit": cost.get("quota_unit") if quota_units is not None else None,
        "list_price_usd_per_mtok": model.get("pricing", {}),
        "api_list_task_cash_usd": token_cost(task, model.get("pricing", {})),
        "aa_benchmark_cost_per_task_usd": (model.get("benchmark_cost") or {}).get(
            "cost_per_task_usd"
        ),
        "cache_assumption": "explicit_cache_token_mix"
        if any(key in task for key in ("expected_cache_hit_tokens", "expected_cache_write_tokens"))
        else "all_input_uncached",
        "aa_performance_indicators": performance,
        "latency_seconds": seconds,
        "latency_basis": latency_basis if seconds is not None else "unknown",
        "local_acceptance_probability": probability,
        "local_lower_95": quality["posterior_lower_95"] if quality else None,
        "expected_cash_per_accepted": cash / probability
        if cash is not None and probability
        else None,
        "expected_seconds_per_accepted": seconds / probability
        if seconds is not None and probability
        else None,
        "selection_cash_usd": cash / probability if cash is not None and probability else cash,
        "selection_latency_seconds": seconds / probability
        if seconds is not None and probability
        else seconds,
        "retry_estimate_basis": "verified_local_posterior_mean"
        if probability
        else "single_attempt_only",
        "retry_estimate_assumption": "constant per-attempt cost/time and independent acceptance"
        if probability
        else None,
    }


def _order(row: dict, objective: str) -> tuple:
    cost = row["estimates"]["selection_cash_usd"]
    seconds = row["estimates"]["selection_latency_seconds"]
    cash_key = (cost is None, cost if cost is not None else math.inf)
    latency_key = (seconds is None, seconds if seconds is not None else math.inf)
    pressure = row["quota_pressure_fraction"]
    reserve_key = (pressure is None, pressure if pressure is not None else math.inf)
    preference = row["task_preference_rank"]
    if objective == "quality":
        return (
            -row["intelligence"],
            cash_key,
            preference,
            reserve_key,
            latency_key,
            row["identity"],
        )
    if objective == "latency":
        return (
            latency_key,
            cash_key,
            preference,
            reserve_key,
            -row["intelligence"],
            row["identity"],
        )
    return (cash_key, preference, reserve_key, latency_key, -row["intelligence"], row["identity"])


def _receipt_valid(decision: dict) -> bool:
    try:
        return decision.get("receipt_id") == digest(
            {k: v for k, v in decision.items() if k != "receipt_id"}
        )
    except (ValueError, TypeError):
        return False


def select_model(
    task: dict,
    candidates: list[dict],
    snapshot: dict,
    *,
    now: float,
    previous: dict | None = None,
    policy: dict | None = None,
) -> dict:
    """Return an auditable recommendation, or a typed hold with no fallback."""
    settings = _policy(task, policy)
    version = snapshot.get("methodology_version")
    offsets = settings.get("methodology_floor_offsets") or {}
    floor_offset = offsets.get(version, 0) if isinstance(version, str) else 0
    role_floor = max(0, settings["min_intelligence"] + floor_offset)
    decision: dict[str, Any] = {
        "schema": "model-selection-decision/1",
        "created_at": now,
        "state": "hold",
        "reason": "no_eligible_current_model",
        "selected": None,
        "task_id": task.get("task_id"),
        "task_kind": task["kind"],
        "ranking": [],
        "exclusions": [],
        "hysteresis": {"applied": False},
        "allocation_policy": {
            "source": settings["allocation_policy_source"],
            "measured_task_win": False,
            "min_intelligence": settings["min_intelligence"],
            "methodology_floor_offset": floor_offset,
            "quality_retention": settings["quality_retention"],
            "preferred_identities": settings["preferred_identities"],
            "quota_reserve": settings["quota_reserve"],
        },
        "evidence": {
            "task_sha256": digest(task),
            "snapshot_sha256": digest(snapshot),
            "source": snapshot.get("source"),
            "coverage": snapshot.get("coverage"),
            "methodology_version": snapshot.get("methodology_version"),
            "observed_at": snapshot.get("observed_at"),
            "policy_sha256": digest(settings),
        },
        "guarantees": {
            "scope": "provided_exactly_bound_current_candidates",
            "global_optimality": False,
            "no_retired_fallback": True,
            "no_provider_request": True,
            "dispatch_requires_fresh_gate": True,
        },
    }
    try:
        validate_snapshot(snapshot)
    except SnapshotError as error:
        decision["reason"] = error.code
        decision["receipt_id"] = digest(decision)
        return decision
    ids = [identity(candidate) for candidate in candidates]
    if len(ids) != len(set(ids)):
        decision["reason"] = "duplicate_runtime_identity"
        decision["receipt_id"] = digest(decision)
        return decision
    pool = []
    for candidate in candidates:
        reasons = eligibility_reasons(task, candidate, snapshot, now=now, policy=policy)
        model = _benchmark(candidate, snapshot)
        estimates = None
        if not reasons and model is not None:
            estimates = _estimates(task, candidate, model, now, settings)
            if estimates["marginal_cash_usd"] is None and not settings["allow_unknown_cash"]:
                reasons.append("cash_cost_unknown")
            if estimates["latency_seconds"] is None and not settings["allow_unknown_latency"]:
                reasons.append("latency_unknown")
            for task_key, estimate_key, reason in [
                ("max_cash_usd", "expected_cash_per_accepted", "cash_budget_exceeded_or_unknown"),
                ("max_latency_seconds", "latency_seconds", "latency_budget_exceeded_or_unknown"),
            ]:
                if task_key in task and (
                    not _finite(task[task_key])
                    or estimates[estimate_key] is None
                    or estimates[estimate_key] > task[task_key]
                ):
                    reasons.append(reason)
            quota = candidate.get("quota") or {}
            if (
                estimates["quota_units"] is not None
                and _finite(quota.get("remaining"))
                and estimates["quota_units"] > quota["remaining"]
            ):
                reasons.append("estimated_quota_exceeds_remaining")
            if "min_local_success_rate" in task:
                lower = estimates["local_lower_95"]
                if (
                    not _finite(task["min_local_success_rate"])
                    or lower is None
                    or lower < task["min_local_success_rate"]
                ):
                    reasons.append("local_quality_floor_unproven")
        if reasons:
            decision["exclusions"].append(
                {
                    "identity": identity(candidate),
                    "reasons": reasons,
                    "quota_pressure_fraction": quota_pressure(candidate.get("quota") or {}),
                }
            )
        else:
            assert model is not None and estimates is not None
            pool.append(
                {
                    "identity": identity(candidate),
                    "provider": candidate["provider"],
                    "model": candidate["model"],
                    "effort": candidate["effort"],
                    "intelligence": model["intelligence"],
                    "estimates": estimates,
                    "benchmark_id": model["id"],
                    "benchmark_reasoning_setting": model["reasoning_setting"],
                    "quota_pressure_fraction": quota_pressure(candidate.get("quota") or {}),
                    "task_preference_rank": (
                        settings["preferred_identities"].index(identity(candidate))
                        if identity(candidate) in settings["preferred_identities"]
                        else len(settings["preferred_identities"])
                    ),
                }
            )
    if pool:
        threshold = max(
            role_floor,
            max(row["intelligence"] for row in pool) * settings["quality_retention"],
        )
        if "min_intelligence" in task:
            if not _finite(task["min_intelligence"]):
                raise ValueError("invalid_min_intelligence")
            threshold = max(threshold, task["min_intelligence"])
        decision["quality_threshold"] = threshold
        qualified = []
        for row in pool:
            if row["intelligence"] < threshold:
                decision["exclusions"].append(
                    {
                        "identity": row["identity"],
                        "reasons": ["relative_task_quality_floor"],
                        "intelligence": row["intelligence"],
                    }
                )
            else:
                qualified.append(row)
        pool = sorted(qualified, key=lambda row: _order(row, settings["objective"]))
        comparisons = [
            {"identity": row["identity"], "intelligence": row["intelligence"], **row["estimates"]}
            for row in pool
        ]
        decision["quality_cost_frontiers"] = {
            field: quality_cost_frontier(comparisons, field)
            for field in (
                "marginal_cash_usd",
                "api_list_task_cash_usd",
                "expected_cash_per_accepted",
                "aa_benchmark_cost_per_task_usd",
            )
        }
    if pool:
        chosen = pool[0]
        if (
            settings["objective"] != "quality"
            and previous
            and _receipt_valid(previous)
            and previous.get("selected")
            and previous.get("evidence", {}).get("task_sha256") == digest(task)
        ):
            old = next(
                (r for r in pool if r["identity"] == previous["selected"].get("identity")), None
            )
            age = now - epoch(previous["created_at"])
            if (
                old
                and old["identity"] != chosen["identity"]
                and old["task_preference_rank"] == chosen["task_preference_rank"]
                and 0 <= age < settings["minimum_dwell_seconds"]
            ):
                axes = (
                    ["selection_latency_seconds", "selection_cash_usd"]
                    if settings["objective"] == "latency"
                    else ["selection_cash_usd", "selection_latency_seconds"]
                )
                improvement = None
                for metric in axes:
                    prior, new = old["estimates"][metric], chosen["estimates"][metric]
                    if prior is not None and new is not None and prior > 0:
                        improvement = (prior - new) / prior
                        break
                    if prior is None and new is not None:
                        improvement = 1.0
                        break
                if (
                    improvement is not None
                    and 0 <= improvement < settings["hysteresis_min_improvement"]
                ):
                    decision["hysteresis"] = {
                        "applied": True,
                        "reason": "small_improvement_inside_dwell",
                        "unhindered_choice": chosen["identity"],
                        "relative_improvement": improvement,
                    }
                    chosen = old
        decision.update(
            state="selected",
            reason="best_under_task_policy",
            selected={k: chosen[k] for k in ("identity", "provider", "model", "effort")},
        )
        decision["ranking"] = [{"rank": i + 1, **row} for i, row in enumerate(pool)]
    decision["receipt_id"] = digest(decision)
    return decision


def dispatch_gate(
    decision: dict,
    task: dict,
    candidates: list[dict],
    snapshot: dict,
    *,
    now: float,
    policy: dict | None = None,
) -> dict:
    """Re-evaluate immediately before an adapter dispatches; does not dispatch."""
    settings = _policy(task, policy)
    if not _receipt_valid(decision):
        return {"allowed": False, "reason": "decision_receipt_invalid"}
    if decision.get("evidence", {}).get("task_sha256") != digest(task):
        return {"allowed": False, "reason": "decision_task_changed"}
    if not _fresh(decision.get("created_at"), now, settings["decision_max_age_seconds"]):
        return {"allowed": False, "reason": "decision_expired"}
    if decision.get("state") != "selected" or not decision.get("selected"):
        return {"allowed": False, "reason": "decision_not_selected"}
    fresh = select_model(task, candidates, snapshot, now=now, previous=decision, policy=policy)
    expected = decision["selected"]["identity"]
    allowed = fresh.get("state") == "selected" and fresh["selected"]["identity"] == expected
    return {
        "allowed": allowed,
        "reason": "fresh_selection_verified" if allowed else "selection_changed_or_ineligible",
        "decision": fresh,
    }
