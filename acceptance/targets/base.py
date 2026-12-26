"""Gateways under test. A target is driven only through OS processes and HTTP.

`kill` and `restart` act on an operating-system process, so a target cannot answer them
with a method that lies: either the process is gone or it is not.
"""

from __future__ import annotations

import abc
import asyncio
import os
import secrets
import signal
import socket
from pathlib import Path

import aiohttp


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def free_fixed_port(low: int = 24500, high: int = 32700) -> int:
    """A free port outside the ephemeral range, for a server that binds after other processes
    (here: the mocks and the harness's own outbound connections) have taken their ports."""
    for _ in range(400):
        port = low + secrets.randbelow(high - low)
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError(f"no free port between {low} and {high}")


class Target(abc.ABC):
    """One failure domain per provider. A gateway that runs every provider in one process
    implements `kill` by killing that process, and the matrix then shows the blast radius."""

    name = "abstract"
    health_path = "/health"

    @abc.abstractmethod
    def base(self, provider: str) -> str:
        """Client base URL for one provider."""

    @abc.abstractmethod
    async def start(self, upstreams: dict[str, str], limits: dict[str, int], plan: set[str]) -> None:
        """Start the gateway with these provider upstreams, concurrency bounds and plan-quota providers."""

    @abc.abstractmethod
    async def kill(self, provider: str) -> None:
        """SIGKILL the failure domain that serves this provider."""

    @abc.abstractmethod
    async def restart(self, provider: str) -> None:
        """Redeploy this provider's failure domain."""

    @abc.abstractmethod
    async def stop(self) -> None:
        """Stop every process of the gateway."""

    def pids(self) -> list[int]:
        """OS pids of every gateway process, for resource checks. Empty means "cannot observe", never "zero"."""
        return []

    def health_url(self, provider: str) -> str:
        """Where the gateway answers a liveness probe for this provider's failure domain."""
        return self.base(provider) + self.health_path

    async def wait_ready(self, provider: str, timeout: float = 20.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        last = "no attempt"
        async with aiohttp.ClientSession() as session:
            while asyncio.get_running_loop().time() <= deadline:
                try:
                    probe = session.get(self.health_url(provider), timeout=aiohttp.ClientTimeout(total=1))
                    async with probe as response:
                        if response.status == 200:
                            return
                        last = f"status {response.status}"
                except (TimeoutError, aiohttp.ClientError) as exc:
                    last = type(exc).__name__  # not listening yet; reported if the deadline passes
                await asyncio.sleep(0.1)
        raise RuntimeError(f"{self.name}: {provider} not ready after {timeout}s (last: {last})")


class ProcessTarget(Target):
    """A gateway made of child processes, one failure domain per entry of `self.procs`. The key is the
    provider for a one-process-per-provider gateway and the process name otherwise."""

    def __init__(self) -> None:
        self.procs: dict[str, asyncio.subprocess.Process] = {}

    @abc.abstractmethod
    async def _spawn(self, key: str) -> None:
        """Start one failure domain and wait until it answers."""

    async def kill(self, key: str) -> None:
        proc = self.procs[key]
        proc.send_signal(signal.SIGKILL)
        await proc.wait()

    async def restart(self, key: str) -> None:
        proc = self.procs[key]
        if proc.returncode is None:
            proc.send_signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        await self._spawn(key)

    async def stop(self) -> None:
        for proc in self.procs.values():
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    def pids(self) -> list[int]:
        return [proc.pid for proc in self.procs.values() if proc.returncode is None]


class GroupedProcessTarget(ProcessTarget):
    """One process per provider, or one shared process for every provider when `shared` is on: the deployment
    choice a third-party gateway brings, and `shared` shows the blast radius of one failure domain.
    `base_path` is appended to the client base URL; `health_path` says where liveness answers."""

    shared = True
    base_path = ""
    ready_timeout_s = 20.0

    def __init__(self, workdir: Path) -> None:
        super().__init__()
        self.workdir = workdir
        self.ports: dict[str, int] = {}  # process key -> port
        self.groups: dict[str, list[str]] = {}  # process key -> providers it serves
        self.upstreams: dict[str, str] = {}
        self.limits: dict[str, int] = {}

    def key(self, provider: str) -> str:
        return "shared" if self.shared else provider

    def base(self, provider: str) -> str:
        return f"http://127.0.0.1:{self.ports[self.key(provider)]}{self.base_path}"

    def health_url(self, provider: str) -> str:
        return f"http://127.0.0.1:{self.ports[self.key(provider)]}{self.health_path}"

    def _pick_port(self) -> int:
        return free_port()

    def _env(self, key: str, own: dict[str, str]) -> dict[str, str]:
        """A clean environment for one process: its own HOME under the workdir, plus the target's variables."""
        state = self.workdir / key
        state.mkdir(parents=True, exist_ok=True)
        return {"HOME": str(state), "PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8"} | own

    async def _launch(self, key: str, *argv: str) -> None:
        """Run `argv` as this key's failure domain, logging to `<key>.log` in the workdir."""
        log = (self.workdir / f"{key}.log").open("ab")
        self.procs[key] = await asyncio.create_subprocess_exec(
            *argv, env=self._env(key), cwd=str(self.workdir), stdout=log, stderr=log
        )

    async def wait_ready(self, provider: str, timeout: float | None = None) -> None:
        await super().wait_ready(provider, self.ready_timeout_s if timeout is None else timeout)

    async def start(self, upstreams: dict[str, str], limits: dict[str, int], plan: set[str]) -> None:
        self.upstreams, self.limits = upstreams, limits
        self.groups = {"shared": list(upstreams)} if self.shared else {p: [p] for p in upstreams}
        for key in self.groups:
            self.ports[key] = self._pick_port()
        await asyncio.gather(*(self._spawn(key) for key in self.groups))

    async def kill(self, provider: str) -> None:
        await super().kill(self.key(provider))

    async def restart(self, provider: str) -> None:
        await super().restart(self.key(provider))
