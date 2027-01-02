"""Additive typed contract on GET /__throttle/admission (mode, freshness, grants)."""

from __future__ import annotations

import asyncio
import json

import pytest

from anthropic_throttle_proxy import config, proxy


@pytest.fixture(autouse=True)
def _clean_bearers(monkeypatch):
    config.bearer_state.clear()
    config.bearer_limiters.clear()
    monkeypatch.setitem(config.state, "upstream_egress_ok", True)
    monkeypatch.delitem(config.state, "upstream_auth_ok", raising=False)
    yield
    config.bearer_state.clear()


def _unified(**over):
    base = {
        "status_5h": "allowed",
        "status_7d": "allowed",
        "util_5h": 0.2,
        "util_7d": 0.4,
        "reset_5h": 9_999_999_999.0,
        "reset_7d": 9_999_999_999.0,
    }
    base.update(over)
    return base


async def _get():
    resp = await proxy.admission(None)
    assert resp.status == 200
    return json.loads(resp.body)


@pytest.mark.parametrize("mode", ["enforce", "fair", "reactive"])
async def test_authoritative_modes_grant_when_open(monkeypatch, mode):
    monkeypatch.setattr(config, "ADMISSION_MODE", mode, raising=False)
    monkeypatch.setattr(config, "ADMISSION_MAX_AGE_S", 20.0, raising=False)
    config.bearer_state["aa11"] = {"unified": _unified()}
    body = await _get()
    assert body["allow"] is True
    assert body["state"] == "open"
    assert body["status"] == "open"
    assert body["mode"] == body["admission_mode"] == mode
    assert body["grants_capacity"] is True
    assert body["expires_at"] - body["observed_at"] == pytest.approx(20.0)
    assert body["max_age_s"] == 20.0


@pytest.mark.parametrize("mode", ["off", "observe", "shadow"])
async def test_advisory_modes_never_grant_capacity(monkeypatch, mode):
    monkeypatch.setattr(config, "ADMISSION_MODE", mode, raising=False)
    config.bearer_state["aa11"] = {"unified": _unified()}
    body = await _get()
    assert body["allow"] is True  # legacy field unchanged (non-breaking)
    assert body["mode"] == mode and body["admission_mode"] == mode
    assert body["grants_capacity"] is False


async def test_closed_authoritative_mode_does_not_grant(monkeypatch):
    monkeypatch.setattr(config, "ADMISSION_MODE", "enforce", raising=False)
    config.bearer_state["aa11"] = {"unified": _unified(status_7d="rejected", util_7d=1.0)}
    body = await _get()
    assert body["allow"] is False
    assert body["state"] == "capped"
    assert body["grants_capacity"] is False


PY_CMD = (
    "import anthropic_throttle_proxy.config as c; print(c.ADMISSION_MODE, c.ADMISSION_MAX_AGE_S)"
)


async def test_config_parses_admission_mode_env_in_subprocess():
    import os
    import sys

    env = {
        **os.environ,
        "THROTTLE_ADMISSION_MODE": "shadow",
        "THROTTLE_ADMISSION_MAX_AGE_S": "7.5",
    }

    async def _read():
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            PY_CMD,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        assert proc.returncode == 0, err.decode()
        return out.decode().split()

    assert await _read() == ["shadow", "7.5"]

    env["THROTTLE_ADMISSION_MODE"] = "bogus"
    env["THROTTLE_ADMISSION_MAX_AGE_S"] = "nan"
    assert await _read() == ["enforce", "15.0"]
