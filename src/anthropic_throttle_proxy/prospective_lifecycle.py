"""One app runtime, initialized before producers and drained after them.

The configuration is fixed at startup. Off ignores even an invalid optional
manifest. No periodic watcher, inferred vendor allowance or hot mode switch.
"""

from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path

from aiohttp import web

from . import config
from .credit_admission import GrantAdmission
from .prospective_admission import OwnerFaulted
from .prospective_config import acquire_custody, runtime_settings
from .prospective_runtime import RUNTIME_KEY, ProspectiveRuntime

# Only the authenticated composition root may set this before app startup.
# No environment manifest or caller header is treated as grant authority.
MONETARY_GUARD_KEY = web.AppKey("verified_monetary_guard", GrantAdmission)

_CUSTODY_KEY = web.AppKey("prospective_file_custody", io.IOBase)
_UNDRAINED_CUSTODY: list[io.IOBase] = []


async def prospective_context(app: web.Application):
    """Install FIRST: aiohttp tears cleanup contexts down in reverse order."""
    mode = os.environ.get("THROTTLE_PROSPECTIVE_MODE", "off")
    guard = app.get(MONETARY_GUARD_KEY)
    paid = config.PROMOTIONAL_CREDIT_ONLY and config.API_KEY_ROUTING_MODE in {"prefer", "overflow"}
    provider_billing = config.FABLE_PROVIDER_BILLING
    if provider_billing and not (config.PI_FABLE_GRANT_ONLY and paid and mode == "off"):
        raise ValueError("provider-managed billing requires the dedicated funded Fable route")
    if config.PI_FABLE_GRANT_ONLY and config.API_KEY_ROUTING_MODE != "off":
        if not paid or config.API_KEY_ROUTING_MODE != "prefer" or not config.LOCAL_API_KEY_SENTINEL:
            raise ValueError("invalid Pi Fable routing policy")
        from .credit_manifest import consume_fable_activation

        if not provider_billing:
            paid = await asyncio.to_thread(
                consume_fable_activation, os.environ.get("THROTTLE_PROMOTIONAL_GRANT_SHA256")
            )
        if not paid:
            guard = None
            config.log("Fable grant held: no fresh activation")
    if paid and guard is None:
        from .credit_manifest import load_systemd_guard

        guard = (
            await asyncio.to_thread(load_systemd_guard, provider_billing=True)
            if provider_billing
            else await asyncio.to_thread(load_systemd_guard)
        )
        app[MONETARY_GUARD_KEY] = guard
    if guard is not None and not isinstance(guard, GrantAdmission):
        raise ValueError("explicit GrantAdmission required")
    if paid:
        # The normal executable must NOT start a positive promotional route
        # using the old rolling-spend check alone. A verified composition root
        # must supply the app's existing guard, never infer authority from
        # caller headers, labels, or an environment path to an arbitrary receipt.
        scope = guard.scope if guard is not None else None
        if (
            scope is None
            or not scope.credential_sha256
            or not scope.api_version
            or scope.credential_source != config.API_KEY_LABEL
            or scope.account != config.API_KEY_ACCOUNT_ID
            or scope.workspace != config.API_KEY_WORKSPACE_ID
            or scope.endpoint != config.UPSTREAM
            or not config.API_KEY_FILE
        ):
            raise ValueError("promotional route requires an explicitly bound app grant")
    if config.PI_FABLE_GRANT_ONLY and paid:
        if (
            set(guard.rates) != {"claude-fable-5-2"}
            or not guard.rates["claude-fable-5-2"].pi_adaptive_cache
        ):
            raise ValueError("Pi Fable requires a dedicated promotional tariff")
        guard.provider_billing = provider_billing
    if config.PI_FABLE_GRANT_ONLY and paid and not provider_billing:
        maximum = None
        if os.environ.get("THROTTLE_FABLE_CONSOLE_SETTLEMENT") == "1":
            maximum = int(os.environ["THROTTLE_FABLE_CONSOLE_ACTIVATION_MICROS"])
            directory = Path(f"/run/user/{os.getuid()}/throttler-fable-confirmed")
            if not os.statvfs(directory).f_flag & os.ST_RDONLY:
                raise ValueError("Fable confirmations require a read-only external mount")
            guard.settlement_directory = directory
        await asyncio.to_thread(guard.bind_finite_activation, maximum)
    if mode == "off" and guard is None:
        yield
        return
    if RUNTIME_KEY in app:
        raise ValueError("prospective runtime already attached")
    if mode == "off":
        # Monetary enforcement is independent of the optional token-budget mode.
        runtime = ProspectiveRuntime(monetary_guard=guard)
        app[RUNTIME_KEY] = runtime
        await runtime.start()
        try:
            yield
        finally:
            await runtime.aclose()
        return
    if mode not in {"observe", "strict"}:
        raise ValueError("THROTTLE_PROSPECTIVE_MODE must be off, observe or strict")
    path = os.environ.get("THROTTLE_PROSPECTIVE_CONFIG", "")
    if not path:
        raise ValueError("enabled prospective admission requires an explicit manifest")
    settings, directory = await asyncio.to_thread(runtime_settings, path, mode)
    runtime = ProspectiveRuntime(**settings, monetary_guard=guard)
    # Pre-listener, nonblocking lock acquisition. No live request performs file
    # operations here; retained app custody also survives a cancelled cleanup.
    handle = acquire_custody(directory, settings["scopes"])
    app[_CUSTODY_KEY] = handle
    app[RUNTIME_KEY] = runtime
    startup_error = None
    try:
        try:
            await runtime.start()
        except BaseException as error:
            startup_error = error
            raise
        yield
    finally:
        try:
            await runtime.aclose()
        except OwnerFaulted as error:
            # PersistenceOwner guarantees this exception only AFTER its drain.
            handle.close()
            if startup_error is not None:
                raise startup_error from error
            raise
        except BaseException as error:
            # Keep custody even if the failed app is garbage-collected. No
            # in-process recovery is offered; process exit releases this lock.
            _UNDRAINED_CUSTODY.append(handle)
            if startup_error is not None:
                raise startup_error from error
            raise
        else:
            handle.close()
        # Timeout/cancellation/unknown failure deliberately keeps the app's lock
        # open. It is NOT proof the worker stopped or permission for a new owner.
