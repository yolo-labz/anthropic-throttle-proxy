from __future__ import annotations

import os

import aiohttp
import pytest

from .checks import Env
from .mock_provider import MockProvider
from .targets import (
    BifrostPerProvider,
    BifrostShared,
    Liar,
    LitellmPerProvider,
    LitellmPerProviderNoRetry,
    LitellmShared,
    LitellmSharedNoRetry,
    ThrottlerLanes,
)

TARGETS = {
    "throttler-lanes": ThrottlerLanes,
    "litellm-shared": LitellmShared,
    "litellm-shared-noretry": LitellmSharedNoRetry,
    "litellm-per-provider": LitellmPerProvider,
    "litellm-per-provider-noretry": LitellmPerProviderNoRetry,
    "bifrost-shared": BifrostShared,
    "bifrost-per-provider": BifrostPerProvider,
    "liar": Liar,
}


async def build(name: str, tmp_path) -> Env:
    mocks = {"alpha": MockProvider("alpha"), "beta": MockProvider("beta")}
    for mock in mocks.values():
        await mock.start()
    target = Liar() if name == "liar" else TARGETS[name](tmp_path)
    await target.start({p: m.url for p, m in mocks.items()}, limits={"alpha": 2, "beta": 4}, plan={"alpha"})
    for mock in mocks.values():
        mock.reset_counters()
    return Env(target=target, mocks=mocks, session=aiohttp.ClientSession())


async def teardown(env: Env) -> None:
    await env.session.close()
    await env.target.stop()
    for mock in env.mocks.values():
        await mock.stop()


@pytest.fixture
async def env(tmp_path):
    built = await build(os.environ.get("ACCEPTANCE_TARGET", "throttler-lanes"), tmp_path)
    yield built
    await teardown(built)


@pytest.fixture
async def liar(tmp_path):
    built = await build("liar", tmp_path)
    yield built
    await teardown(built)
