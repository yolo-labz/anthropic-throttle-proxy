"""LiteLLM proxy (`litellm[proxy]` 1.113.3, installed in the candidates clone's `.venv`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .base import GroupedProcessTarget


class Litellm(GroupedProcessTarget):
    """`shared=True`: one proxy process serves both models, which is LiteLLM's normal deployment shape.
    `shared=False`: one process per provider. `retries=False` adds the proxy's explicit no-retry settings,
    to measure the same shape without its retry and cooldown machinery.

    Adaptations, all inside the target: the proxy runs without a master key behind the
    `dangerously_permit_weak_or_unset_master_key` flag (1.113.3 refuses to start otherwise), so the
    harness bearer reaches no key check; `max_parallel_requests` carries the harness concurrency bound;
    `plan` has no LiteLLM meaning and is ignored.
    """

    name = "litellm"
    health_path = "/health/liveliness"
    ready_timeout_s = 75.0  # 24 s measured for one process on one CPU
    retries = True

    def _config(self, key: str) -> dict:
        from ..checks import MODELS  # local import: checks imports this package

        config: dict = {
            "model_list": [
                {
                    "model_name": MODELS[provider],
                    "litellm_params": {
                        "model": f"anthropic/{MODELS[provider]}",
                        "api_base": self.upstreams[provider],
                        "api_key": f"acceptance-{provider}",
                        "max_parallel_requests": self.limits.get(provider, 4),
                    },
                }
                for provider in self.groups[key]
            ],
            "litellm_settings": {"drop_params": True},
            "general_settings": {"dangerously_permit_weak_or_unset_master_key": True},
            "telemetry": False,
        }
        if not self.retries:
            config["litellm_settings"]["num_retries"] = 0
            config["router_settings"] = {"num_retries": 0, "retry_after": 0, "disable_cooldowns": True}
        return config

    def _env(self, key: str) -> dict[str, str]:
        return super()._env(key, {"LITELLM_LOG": "ERROR", "NO_COLOR": "1"})

    async def _spawn(self, key: str) -> None:
        path = self.workdir / f"{key}.yaml"
        path.write_text(json.dumps(self._config(key), indent=2) + "\n")
        await self._launch(
            key,
            str(Path(sys.executable).with_name("litellm")),
            "--config",
            str(path),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.ports[key]),
            "--num_workers",
            "1",
        )
        await self.wait_ready(self.groups[key][0])


class LitellmShared(Litellm):
    name = "litellm-shared"
    shared = True


class LitellmPerProvider(Litellm):
    name = "litellm-per-provider"
    shared = False


class LitellmSharedNoRetry(LitellmShared):
    name = "litellm-shared-noretry"
    retries = False


class LitellmPerProviderNoRetry(LitellmPerProvider):
    name = "litellm-per-provider-noretry"
    retries = False
