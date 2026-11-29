"""Force worker completion ordering without changing production deadlines."""

import asyncio
import threading
from concurrent.futures import wait

import pytest
from test_prospective_admission import KEY, OTHER, SETTLE_WAIT_S, scope_at

from anthropic_throttle_proxy.prospective_admission import (
    OwnerFaulted,
    OwnerUnavailable,
    PersistenceOwner,
)


def make_owner(path):
    return PersistenceOwner(
        [scope_at(path)], max_pending=1, wait_timeout=SETTLE_WAIT_S, clock=lambda: 1000.0
    )


async def prepare_operation(owner, operation):
    if operation == "snapshot":
        await owner.start()
        # Isolate snapshot ordering; startup has its own forced-completion case.
        await asyncio.wait_for(owner._idle.wait(), SETTLE_WAIT_S)


async def invoke(owner, operation):
    return await owner.start() if operation == "start" else await owner.snapshot(KEY)


async def close_owner(owner, *, faulted):
    if faulted:
        with pytest.raises(OwnerFaulted):
            await owner.aclose()
    else:
        await owner.aclose()
    assert owner.pending == 0


def complete_before_wrapping(owner, monkeypatch):
    submit = owner._executor.submit

    def completed_submit(*args, **kwargs):
        future = submit(*args, **kwargs)
        # Test-only barrier: real worker execution finishes BEFORE wrap_future.
        # Production never blocks the loop waiting for an executor.
        _done, pending = wait([future], timeout=SETTLE_WAIT_S)
        assert not pending, "fixture worker did not complete"
        return future

    monkeypatch.setattr(owner._executor, "submit", completed_submit)


@pytest.mark.parametrize("operation", ["start", "snapshot"])
@pytest.mark.parametrize("fails", [False, True])
async def test_completed_worker_releases_before_public_return(
    tmpfs_state_path, monkeypatch, operation, fails
):
    owner = make_owner(tmpfs_state_path)
    failure = OSError("completed-worker fixture failure")
    await prepare_operation(owner, operation)
    complete_before_wrapping(owner, monkeypatch)
    if fails:

        def fail(*_args):
            raise failure

        monkeypatch.setattr(owner, "_load" if operation == "start" else "_snapshot", fail)
    try:
        if fails:
            with pytest.raises(OSError) as caught:
                await invoke(owner, operation)
            assert caught.value is failure
            assert owner.faulted
        else:
            result = await invoke(owner, operation)
            assert result == (None if operation == "start" else {"requests": 0, "tokens": 0})
            assert not owner.faulted
        assert owner.pending == 0, "completed public wait must include permit bookkeeping"
        if not fails:
            with pytest.raises(ValueError, match="scope"):
                async with owner.reserve(OTHER, 1, 1):
                    pytest.fail("unknown scope yielded")
            with pytest.raises(ValueError, match="integer"):
                async with owner.reserve(KEY, True, 1):
                    pytest.fail("invalid token cost yielded")
            assert owner.pending == 0
            async with owner.reserve(KEY, 1, 1) as ticket:
                ticket.handoff()  # offline fixture only; no transport
            assert owner.pending == 0
    finally:
        await close_owner(owner, faulted=fails)


@pytest.mark.parametrize("operation", ["start", "snapshot"])
@pytest.mark.parametrize("abandon", ["cancel", "timeout"])
@pytest.mark.parametrize("fails", [False, True])
async def test_abandoned_wait_retains_permit_until_worker_finishes(
    tmpfs_state_path, monkeypatch, operation, abandon, fails
):
    owner = make_owner(tmpfs_state_path)
    await prepare_operation(owner, operation)
    loop = asyncio.get_running_loop()
    entered, released = asyncio.Event(), threading.Event()
    calls, loop_errors = [], []
    method = "_load" if operation == "start" else "_snapshot"
    original = getattr(owner, method)
    previous_handler = loop.get_exception_handler()

    def held(*args):
        calls.append(threading.get_ident())
        loop.call_soon_threadsafe(entered.set)
        if not released.wait(SETTLE_WAIT_S):
            raise TimeoutError("fixture did not release worker")
        if fails:
            raise OSError("late-worker fixture failure")
        return original(*args)

    monkeypatch.setattr(owner, method, held)
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))
    # This explicit deadline is the behavior under test, not a setup/cleanup budget.
    monkeypatch.setattr(owner, "_wait_timeout", 0.1 if abandon == "timeout" else SETTLE_WAIT_S)
    caller = asyncio.create_task(invoke(owner, operation))
    try:
        await asyncio.wait_for(entered.wait(), SETTLE_WAIT_S)
        if abandon == "cancel":
            caller.cancel()
        with pytest.raises(asyncio.CancelledError if abandon == "cancel" else TimeoutError):
            await caller
        assert owner.pending == 1 and not owner.faulted
        assert calls and calls[0] != threading.get_ident()
        with pytest.raises(OwnerUnavailable):
            await owner.snapshot(KEY)
    finally:
        released.set()
        # The deadline assertion is complete; durable cleanup keeps the existing bound.
        monkeypatch.setattr(owner, "_wait_timeout", SETTLE_WAIT_S)
        try:
            await asyncio.wait_for(owner._idle.wait(), SETTLE_WAIT_S)
            if operation == "start" and not fails:
                await owner.start()  # same completed startup, no second worker operation
            await close_owner(owner, faulted=fails)
            assert len(calls) == 1
            assert owner.faulted is fails
            drained = asyncio.Event()
            loop.call_soon(drained.set)
            await drained.wait()
            assert not loop_errors, "late completion must retain/observe worker exceptions"
        finally:
            loop.set_exception_handler(previous_handler)
