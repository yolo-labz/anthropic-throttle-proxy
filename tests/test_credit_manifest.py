"""Production composition-root wiring, exercised without external credentials or I/O."""

import hashlib
import json
from dataclasses import asdict, replace

import pytest
from aiohttp import web
from test_credit_monetary_bridge import BODY, RATE, SCOPE, SELECTED, make

from anthropic_throttle_proxy import config, credit_cycle
from anthropic_throttle_proxy.credit_manifest import load_systemd_guard
from anthropic_throttle_proxy.prospective_lifecycle import (
    MONETARY_GUARD_KEY,
    prospective_context,
)
from anthropic_throttle_proxy.prospective_runtime import RUNTIME_KEY, LocalProspectiveRefusal


def fixture(tmp_path):
    guard = make(tmp_path, cap=10_500)
    d = tmp_path / "systemd-credentials"
    d.mkdir(mode=0o700)
    scope = asdict(replace(SCOPE, credential_sha256="d" * 64, api_version="2023-06-01"))
    scope.pop("authority_valid_until")
    scope.pop("authorized_cap_micros")
    manifest = {
        "schema": 1,
        "wallet_observed_at": 1,
        "authority_valid_until": 30,
        "cap_micros": 10_500,
        "ledger_path": str(guard.path.resolve()),
        "scope": scope,
        "rates": [asdict(RATE)],
    }
    return guard, d, manifest


def write(d, manifest):
    raw = json.dumps(manifest).encode()
    p = d / "promotional-grant.json"
    p.write_bytes(raw)
    p.chmod(0o400)
    return {
        "CREDENTIALS_DIRECTORY": str(d),
        "THROTTLE_PROMOTIONAL_GRANT_SHA256": hashlib.sha256(raw).hexdigest(),
    }


def test_real_loader_bound_grant(tmp_path):
    guard, d, manifest = fixture(tmp_path)
    loaded = load_systemd_guard(environ=write(d, manifest), clock=lambda: 10)
    assert loaded.path == guard.path
    assert loaded.scope.credential_sha256 == "d" * 64
    assert loaded.scope.authority_valid_until == 30
    assert loaded.scope.authorized_cap_micros == 10_500


@pytest.mark.parametrize(
    "change",
    [
        {"schema": True},
        {"wallet_observed_at": 11},
        {"authority_valid_until": 10},
        {"authority_valid_until": 101},
        {"cap_micros": 10_501},
        {"rates": []},
        {"rates": [asdict(replace(RATE, valid_until=9))]},
        {"ledger_path": "/nonexistent/credit-ledger.json"},
    ],
)
def test_refuse_unqualified_evidence(tmp_path, change):
    guard, d, manifest = fixture(tmp_path)
    env = write(d, manifest | change)
    with pytest.raises(ValueError, match="approved current app grant"):
        load_systemd_guard(environ=env, clock=lambda: 10)
    assert credit_cycle.snapshot(guard.path)["entries"] == 0


def test_missing_pin_and_unapproved_bytes(tmp_path):
    guard, d, manifest = fixture(tmp_path)
    env = write(d, manifest)
    for change in (
        {"THROTTLE_PROMOTIONAL_GRANT_SHA256": "e" * 64},
        {"THROTTLE_PROMOTIONAL_GRANT_SHA256": ""},
    ):
        with pytest.raises(ValueError):
            load_systemd_guard(environ=env | change, clock=lambda: 10)
    assert credit_cycle.snapshot(guard.path)["entries"] == 0


def test_symlink_or_public_manifest_refused(tmp_path):
    guard, d, manifest = fixture(tmp_path)
    env = write(d, manifest)
    p = d / "promotional-grant.json"
    p.chmod(0o644)
    with pytest.raises(ValueError):
        load_systemd_guard(environ=env, clock=lambda: 10)
    p.chmod(0o400)
    p.rename(d / "copy")
    p.symlink_to(d / "copy")
    with pytest.raises(ValueError):
        load_systemd_guard(environ=env, clock=lambda: 10)


@pytest.mark.asyncio
async def test_startup_loads_guard_before_listener_and_expires(tmp_path, monkeypatch):
    guard, d, manifest = fixture(tmp_path)
    env = write(d, manifest)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("THROTTLE_PROSPECTIVE_MODE", "off")
    monkeypatch.setattr(config, "PROMOTIONAL_CREDIT_ONLY", True)
    monkeypatch.setattr(config, "API_KEY_ROUTING_MODE", "prefer")
    monkeypatch.setattr(config, "API_KEY_LABEL", SCOPE.credential_source)
    monkeypatch.setattr(config, "API_KEY_ACCOUNT_ID", SCOPE.account)
    monkeypatch.setattr(config, "API_KEY_WORKSPACE_ID", SCOPE.workspace)
    monkeypatch.setattr(config, "UPSTREAM", SCOPE.endpoint)
    monkeypatch.setattr(config, "API_KEY_FILE", "/fixture/nonsecret")
    now = [10]
    monkeypatch.setattr("anthropic_throttle_proxy.credit_manifest.time.time", lambda: now[0])
    app = web.Application()
    app.cleanup_ctx.append(prospective_context)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        assert MONETARY_GUARD_KEY in app
        runtime = app[RUNTIME_KEY]
        async with runtime.reserve(SELECTED, BODY) as permit:
            now[0] = 30
            with pytest.raises(LocalProspectiveRefusal):
                permit.handoff()
        assert credit_cycle.snapshot(guard.path)["exposure"] == 0
        with pytest.raises(LocalProspectiveRefusal):
            async with runtime.reserve(SELECTED, BODY):
                pytest.fail("expired authority admitted")
    finally:
        await runner.cleanup()
