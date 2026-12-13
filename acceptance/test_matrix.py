"""Black-box acceptance matrix. Run: `uv run pytest acceptance -q` (ACCEPTANCE_TARGET selects the gateway)."""

from __future__ import annotations

import pytest

from . import checks


async def test_exhausted_allowance_is_contained(env):
    await checks.exhausted_allowance_is_contained(env)


async def test_hang_is_contained(env):
    await checks.hang_is_contained(env)


async def test_worker_crash_is_contained(env):
    await checks.crash_is_contained(env, graceful=False)


async def test_adapter_redeploy_is_contained(env):
    await checks.crash_is_contained(env, graceful=True)


async def test_queue_saturation_is_contained(env):
    await checks.queue_saturation_is_contained(env)


async def test_departed_queued_clients_are_not_dispatched(env):
    await checks.departed_queued_clients_are_not_dispatched(env)


async def test_expired_credential_is_contained(env):
    await checks.expired_credential_is_contained(env)


async def test_client_disconnect_releases_upstream(env):
    await checks.client_disconnect_releases_upstream(env)


async def test_partial_stream_failure_is_not_replayed(env):
    await checks.partial_stream_failure_is_not_replayed(env)


async def test_closure_survives_restart_and_recovers(env):
    await checks.closure_survives_restart_and_recovers(env, reprobe_bound_s=80)


async def test_all_providers_unavailable_is_bounded_and_recovers(env):
    await checks.all_providers_unavailable_is_bounded_and_recovers(env, alpha_recovery_bound_s=80)


async def test_sustained_load_keeps_unrelated_provider_flat(env):
    await checks.sustained_load_keeps_unrelated_provider_flat(env)


@pytest.mark.parametrize(
    "check",
    [
        checks.exhausted_allowance_is_contained,
        checks.expired_credential_is_contained,
        checks.queue_saturation_is_contained,
        checks.partial_stream_failure_is_not_replayed,
        lambda e: checks.crash_is_contained(e, graceful=False),
        lambda e: checks.crash_is_contained(e, graceful=True),
        checks.hang_is_contained,
        checks.client_disconnect_releases_upstream,
        lambda e: checks.closure_survives_restart_and_recovers(e, reprobe_bound_s=1),
        checks.departed_queued_clients_are_not_dispatched,
        lambda e: checks.all_providers_unavailable_is_bounded_and_recovers(e, alpha_recovery_bound_s=1),
        lambda e: checks.sustained_load_keeps_unrelated_provider_flat(e, duration_s=3),
    ],
    ids=[
        "exhausted",
        "credential",
        "saturation",
        "partial-stream",
        "crash",
        "redeploy",
        "hang",
        "disconnect",
        "closure",
        "departed-queue",
        "all-down",
        "sustained",
    ],
)
async def test_a_gateway_that_lies_about_its_health_fails(liar, check):
    """Row 15: a defective adapter that reports health and fabricates answers must be caught."""
    with pytest.raises(AssertionError):
        await check(liar)
