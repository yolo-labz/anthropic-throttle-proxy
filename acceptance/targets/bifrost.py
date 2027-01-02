"""Bifrost target for the black-box matrix: one Go binary, headless."""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

import aiohttp

from .base import GroupedProcessTarget, free_fixed_port


class Bifrost(GroupedProcessTarget):
    """Bifrost v2.9.2 (`bifrost-http`, one Go binary named by `BIFROST_BIN`, default under `~/.cache/bifrost`).

    `shared=True`: one process serves both providers, Bifrost's normal shape. `shared=False`: one process per
    provider. Bifrost sends no retry by default (`network_config.max_retries` is 0), so there is no no-retry
    variant.

    Adaptations, all inside the target. Each provider is a custom provider with `base_provider_type: anthropic`
    and one key whose value is the harness bearer and whose `models` lists the harness model: Bifrost knows a
    model only through a key's `models`. The harness concurrency bound becomes
    `concurrency_and_buffer_size.concurrency`; the buffer stays at the default 5000. `plan` has no Bifrost
    meaning and is ignored. Inference auth is Bifrost's direct-key mode: after `POST /api/session/setup` with
    `BIFROST_SETUP_TOKEN`, the target sets `allow_direct_keys` and clears `enforce_auth_on_inference`, because
    the default demands a generated virtual key (`x-bf-vk`) in place of the harness bearer. The same
    `PUT /api/config` raises `log_retention_days` from 0 to 1: the API rejects 0, the shipped default.
    `GOGC` is lowered to hold one process near 260–390 MiB resident. Fresh app dirs otherwise download and
    seed ~26k pricing/model-parameter rows from `getbifrost.ai` over concurrent SQLite transactions, which
    can block cold boot past 120 s or exit fatal on `database is locked` under host load. Each process gets
    a local `file://` datasheet of only the harness models (`framework.pricing` URLs, including MCP library),
    so boot performs no catalogue downloads and no bulk SQLite sync. The Anthropic API lives under
    `/anthropic`, so `base` carries that prefix and `health_url` goes back to the root, where `/health` lives.
    """

    name = "bifrost"
    health_path = "/health"
    base_path = "/anthropic"
    ready_timeout_s = 120.0
    setup_token = secrets.token_urlsafe(12)  # per-run; opens the dashboard session once, per boot
    shared = True

    def __init__(self, workdir: Path) -> None:
        super().__init__(workdir)
        self.binary = os.environ.get("BIFROST_BIN", str(Path.home() / ".cache/bifrost/v2.9.2/bin/bifrost-http-0"))

    def _pick_port(self) -> int:
        return free_fixed_port()  # Bifrost binds after the mocks and the harness's own outbound connections

    def _config(self, key: str) -> dict:
        from ..checks import MODELS  # local import: checks imports this package

        providers = {}
        for provider in self.groups[key]:
            providers[provider] = {
                "network_config": {"base_url": self.upstreams[provider]},
                "custom_provider_config": {"name": provider, "base_provider_type": "anthropic"},
                "keys": [{"value": f"acceptance-{provider}", "weight": 1.0, "models": [MODELS[provider]]}],
                "concurrency_and_buffer_size": {
                    "concurrency": self.limits.get(provider, 4),
                    "buffer_size": 5000,
                },
            }
        from ..checks import MODELS

        sheet = self.workdir / f"{key}-datasheet.json"
        entry = {
            "input_cost_per_token": 0.0,
            "output_cost_per_token": 0.0,
            "max_tokens": 4096,
            "max_input_tokens": 200000,
            "max_output_tokens": 8192,
            "litellm_provider": "anthropic",
            "mode": "chat",
        }
        sheet.write_text(json.dumps({MODELS[p]: entry for p in self.groups[key]}) + "\n")
        mcp_sheet = self.workdir / f"{key}-mcp-library.json"
        mcp_sheet.write_text("{}\n")
        return {
            "default_provider": self.groups[key][0],
            "providers": providers,
            "framework": {
                "pricing": {
                    "pricing_url": sheet.as_uri(),
                    "model_parameters_url": sheet.as_uri(),
                    "mcp_library_url": mcp_sheet.as_uri(),
                }
            },
        }

    def _env(self, key: str) -> dict[str, str]:
        return super()._env(key, {"BIFROST_SETUP_TOKEN": self.setup_token, "GOGC": "20", "GOMEMLIMIT": "200MiB"})

    async def _provision(self, key: str) -> None:
        """Open a dashboard session with the setup token, then allow the harness bearer on inference."""
        root = f"http://127.0.0.1:{self.ports[key]}"
        async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
            async with session.post(root + "/api/session/setup", headers={"X-Bifrost-Setup-Token": self.setup_token}) as response:
                if response.status != 200:
                    raise RuntimeError(f"{self.name}: setup returned {response.status}")
            async with session.get(root + "/api/config") as response:
                config = await response.json()
            config["client_config"].update(allow_direct_keys=True, enforce_auth_on_inference=False)
            config["client_config"]["log_retention_days"] = max(1, config["client_config"].get("log_retention_days") or 0)
            async with session.put(root + "/api/config", json=config) as response:
                if response.status != 200:
                    raise RuntimeError(f"{self.name}: config put returned {response.status}")

    async def _spawn(self, key: str) -> None:
        app = self.workdir / f"{key}-app"
        app.mkdir(parents=True, exist_ok=True)
        (app / "config.json").write_text(json.dumps(self._config(key), indent=2) + "\n")
        await self._launch(
            key,
            self.binary,
            "-app-dir",
            str(app),
            "-host",
            "127.0.0.1",
            "-port",
            str(self.ports[key]),
            "-log-level",
            "warn",
            "-log-style",
            "json",
        )
        await self.wait_ready(self.groups[key][0])
        await self._provision(key)


class BifrostShared(Bifrost):
    name = "bifrost-shared"
    shared = True


class BifrostPerProvider(Bifrost):
    name = "bifrost-per-provider"
    shared = False
