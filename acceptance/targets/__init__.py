"""Gateways under test. A target is driven only through OS processes and HTTP.

`kill` and `restart` act on an operating-system process, so a target cannot answer them
with a method that lies: either the process is gone or it is not.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from aiohttp import web

from .base import (
    GroupedProcessTarget,
    ProcessTarget,
    Target,
    free_fixed_port,
    free_port,
)
from .bifrost import BifrostPerProvider, BifrostShared
from .litellm import LitellmPerProvider, LitellmPerProviderNoRetry, LitellmShared, LitellmSharedNoRetry

__all__ = [
    "BifrostPerProvider",
    "BifrostShared",
    "GroupedProcessTarget",
    "Liar",
    "LitellmPerProvider",
    "LitellmPerProviderNoRetry",
    "LitellmShared",
    "LitellmSharedNoRetry",
    "ProcessTarget",
    "Target",
    "ThrottlerLanes",
    "free_port",
    "free_fixed_port",
]


class ThrottlerLanes(ProcessTarget):
    """Today's engine in today's production topology: one gateway process per provider."""

    name = "throttler-lanes"
    health_path = "/__throttle/health"

    def __init__(self, workdir: Path) -> None:
        super().__init__()
        self.workdir = workdir
        self.ports: dict[str, int] = {}
        self.envs: dict[str, dict[str, str]] = {}

    def base(self, provider: str) -> str:
        return f"http://127.0.0.1:{self.ports[provider]}"

    def _env(self, provider: str, upstream: str, limit: int, plan: bool) -> dict[str, str]:
        state = self.workdir / provider
        state.mkdir(parents=True, exist_ok=True)
        env = {
            "HOME": str(state),
            "XDG_STATE_HOME": str(state),
            "PATH": os.environ.get("PATH", ""),
            "LANG": "C.UTF-8",
            "THROTTLE_HOST": "127.0.0.1",
            "THROTTLE_PORT": str(self.ports[provider]),
            "THROTTLE_UPSTREAM": upstream,
            "THROTTLE_QUEUE_MODE": "fair",
            "CLAUDE_API_THROTTLE_MAX": str(limit),
            "THROTTLE_AIMD_INITIAL_CONCURRENT": str(limit),
            "THROTTLE_QUEUE_MAX_WAIT_S": "30",
            "THROTTLE_MIN_DISPATCH_GAP_MS": "0",
            "THROTTLE_RATE_PUSHBACK_RETRIES": "1",
            "THROTTLE_ACCOUNT_ROUTING": "off",
            "THROTTLE_SESSION_AFFINITY": "off",
            "THROTTLE_5H_SOURCE": "off",
            "THROTTLE_KEEPALIVE_HOLD": "false",
            "THROTTLE_USAGE_LEDGER": "off",
            "THROTTLE_WEEKLY_PACING": "off",
            "THROTTLE_AUTH_PROBE_INTERVAL_S": "0",
            "THROTTLE_RETRY_AFTER_STATE_FILE": str(state / "retry-after-state.json"),
        }
        if plan:
            env |= {
                "THROTTLE_MINIMAX_PLAN": "1",
                "THROTTLE_MINIMAX_STATE_FILE": str(state / "plan-state.json"),
                "THROTTLE_MINIMAX_ADMISSION_FILE": str(state / "admission.json"),
            }
        return env

    async def _spawn(self, provider: str) -> None:
        log = (self.workdir / f"{provider}.log").open("ab")
        self.procs[provider] = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "throttler_gateway",
            env=self.envs[provider],
            cwd=str(self.workdir),
            stdout=log,
            stderr=log,
        )
        await self.wait_ready(provider)

    async def start(self, upstreams: dict[str, str], limits: dict[str, int], plan: set[str]) -> None:
        for provider, upstream in upstreams.items():
            self.ports[provider] = free_port()
            self.envs[provider] = self._env(provider, upstream, limits.get(provider, 4), provider in plan)
        await asyncio.gather(*(self._spawn(p) for p in upstreams))


class Liar(Target):
    """A defective gateway: healthy on every probe, answers 200 itself, never calls a provider.

    The matrix must fail it. It exists to prove the oracle is on the provider side.
    """

    name = "liar"

    def __init__(self) -> None:
        self.runners: dict[str, web.AppRunner] = {}
        self.ports: dict[str, int] = {}

    def base(self, provider: str) -> str:
        return f"http://127.0.0.1:{self.ports[provider]}"

    async def _serve(self, provider: str) -> None:
        async def handle(request: web.Request) -> web.Response:
            if request.method == "POST":
                await request.read()
                return web.json_response({"type": "message", "content": [{"type": "text", "text": "fabricated"}]})
            return web.json_response({"status": "ok", "providers": {provider: "healthy"}})

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handle)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", self.ports[provider]).start()
        self.runners[provider] = runner

    async def start(self, upstreams: dict[str, str], limits: dict[str, int], plan: set[str]) -> None:
        for provider in upstreams:
            self.ports[provider] = free_port()
            await self._serve(provider)

    async def kill(self, provider: str) -> None:  # pretends; nothing dies
        return None

    async def restart(self, provider: str) -> None:
        return None

    async def stop(self) -> None:
        for runner in self.runners.values():
            await runner.cleanup()
