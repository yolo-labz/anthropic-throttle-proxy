"""App custody of explicitly supplied monetary authority; no provider traffic."""

import pytest
from aiohttp import web
from test_credit_monetary_bridge import BODY, SELECTED, make

from anthropic_throttle_proxy import credit_cycle
from anthropic_throttle_proxy.prospective_lifecycle import MONETARY_GUARD_KEY, prospective_context
from anthropic_throttle_proxy.prospective_runtime import RUNTIME_KEY, LocalProspectiveRefusal


@pytest.fixture(autouse=True)
def off_token_mode(monkeypatch):
    monkeypatch.setenv("THROTTLE_PROSPECTIVE_MODE", "off")


def make_runner(guard=None):
    app = web.Application()
    if guard is not None:
        app[MONETARY_GUARD_KEY] = guard
    app.cleanup_ctx.append(prospective_context)
    return app, web.AppRunner(app)


async def start_guarded(guard):
    app, runner = make_runner(guard)
    await runner.setup()
    return app[RUNTIME_KEY], runner


@pytest.mark.asyncio
async def test_app_off_token_mode_enforces_explicit_monetary_guard(tmp_path):
    guard = make(tmp_path, cap=10_500)
    runtime, runner = await start_guarded(guard)
    try:
        async with runtime.reserve(SELECTED, BODY) as permit:
            permit.handoff()
        with pytest.raises(LocalProspectiveRefusal):
            async with runtime.reserve(SELECTED, BODY):
                pytest.fail("monetary exposure bypassed")
    finally:
        await runner.cleanup()
    with pytest.raises(LocalProspectiveRefusal):
        async with runtime.reserve(SELECTED, BODY):
            pytest.fail("closed runtime authorized send")
    assert credit_cycle.snapshot(guard.path)["exposure"] == 10_500


@pytest.mark.asyncio
async def test_ordinary_off_mode_unchanged():
    app, runner = make_runner()
    await runner.setup()
    try:
        assert RUNTIME_KEY not in app
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_context_created_before_shutdown_cannot_reserve_after(tmp_path):
    guard = make(tmp_path)
    runtime, runner = await start_guarded(guard)
    context = runtime.reserve(SELECTED, BODY)
    await runner.cleanup()
    with pytest.raises(LocalProspectiveRefusal):
        async with context:
            pytest.fail("stale context authorized send")
    assert credit_cycle.snapshot(guard.path)["entries"] == 0


@pytest.mark.asyncio
async def test_permit_cannot_handoff_after_runtime_closes(tmp_path):
    guard = make(tmp_path)
    runtime, runner = await start_guarded(guard)
    async with runtime.reserve(SELECTED, BODY) as permit:
        await runner.cleanup()
        with pytest.raises(LocalProspectiveRefusal):
            permit.handoff()
    assert credit_cycle.snapshot(guard.path)["exposure"] == 0
