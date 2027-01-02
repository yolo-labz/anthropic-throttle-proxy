#!/usr/bin/env python3
"""Offline benchmark and parity harness for warm main dashboard renders.

Renders /ui, /ui/overview, /ui/gateway and /ui/stats over synthetic fixtures
(no network, credentials, service or production writes) and reports wall-time
and thread-CPU p50/p95 plus tracemalloc peak memory.

Use --presentation-file <path> to load `ui/presentation.py` from an extracted
baseline file (e.g. `git show HEAD~1:src/anthropic_throttle_proxy/ui/presentation.py
> /tmp/presentation-base.py`) in a separate process with identical fixtures.

Examples:
  python scripts/benchmark_ui_dashboard.py --runs 50 --out cand-1.json
  git show HEAD~1:src/anthropic_throttle_proxy/ui/presentation.py > /tmp/pres-base.py
  python scripts/benchmark_ui_dashboard.py --runs 50 \
      --presentation-file /tmp/pres-base.py --out base-1.json
  python scripts/benchmark_ui_dashboard.py --parity-file /tmp/pres-base.py
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import importlib
import importlib.machinery
import importlib.util
import json
import math
import os
import sys
import tempfile
import time
import tracemalloc
import types
from datetime import UTC, datetime
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import make_mocked_request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from anthropic_throttle_proxy import accounts as accounts_mod
from anthropic_throttle_proxy import config as _config
from anthropic_throttle_proxy import fleet_ui_config
from anthropic_throttle_proxy import lanes as lanes_mod
from anthropic_throttle_proxy.limiter import FairBearerLimiter
from anthropic_throttle_proxy.ui import presentation as _default_presentation
from anthropic_throttle_proxy.ui import routes


def _load_module_from_source(name: str, package: str, source: str) -> types.ModuleType:
    tmp = Path(tempfile.mkdtemp(prefix="throttler-pres-rev-")) / "presentation.py"
    tmp.write_text(source, encoding="utf-8")
    loader = importlib.machinery.SourceFileLoader(name, str(tmp))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    module.__package__ = package
    sys.modules[name] = module
    loader.exec_module(module)
    return module


def _install_presentation_file(path: Path) -> None:
    import anthropic_throttle_proxy.ui as ui_pkg

    name = f"{ui_pkg.__name__}.presentation"
    module = _load_module_from_source(name, ui_pkg.__name__, path.read_text(encoding="utf-8"))
    sys.modules[name] = module
    ui_pkg.presentation = module


def _configure_env() -> None:
    os.environ["THROTTLE_LANE_REGISTRY_FILE"] = "/nonexistent/throttler-bench-lane-registry.json"
    for key in (
        "THROTTLE_USAGE_SUMMARY_PATH",
        "THROTTLE_VDO_SNAPSHOT_PATH",
        "THROTTLE_MIMO_REPORT",
        "THROTTLE_MIMO_DESKTOP_REPORT",
        "THROTTLE_FLEET_HEALTH",
    ):
        os.environ.pop(key, None)


_configure_env()

NOW = datetime(2027, 1, 2, 15, 0, tzinfo=UTC).timestamp()
FIXTURE = ROOT / "specs/380-usage-panel/usage-summary.v1.example.json"
TARGETS = ("overview_page", "overview_partial", "gateway_page", "stats_partial")


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)]


def _write_report(tmp: Path, n_lanes: int = 36) -> None:
    kinds = ["codex", "zai", "mimo", "copilot", "deepseek", "groq"]
    lanes: list[dict] = []
    for i in range(n_lanes):
        kind = kinds[i % len(kinds)]
        row: dict = {
            "id": f"{kind}:seat-{i:02d}",
            "kind": kind,
            "status": ("ok", "ok", "ok", "exhausted", "stale", "refused")[i % 6],
            "plan": "synthetic-pro",
        }
        if kind in ("codex", "zai", "mimo"):
            row["meters"] = [
                {
                    "limitId": "5h",
                    "usedPercent": (i * 7) % 105,
                    "windowMins": 300,
                    "resetsAt": NOW + 3600 + i * 60,
                },
                {
                    "limitId": "7d",
                    "usedPercent": (i * 3) % 100,
                    "windowMins": 10080,
                    "resetsAt": NOW + 5 * 86400 + i * 300,
                },
            ]
        elif kind == "copilot":
            row["quotas"] = {
                "premium_interactions": {"percentRemaining": 40, "entitlement": 300},
                "chat": {"percentRemaining": 100, "unlimited": True},
            }
        else:
            row["balance"] = 12.5 + i
            row["currency"] = "USD"
        if i % 5 == 0:
            row["billing"] = {
                "current": True,
                "planStatus": "active",
                "autoRenew": True,
                "cycle": "monthly",
                "renewalAmount": 20,
                "currency": "USD",
                "nextRenewDate": "2027-02-01",
                "paymentType": "CARD",
            }
        lanes.append(row)
    report = tmp / "lanes.json"
    report.write_text(
        json.dumps(
            {
                "generatedAt": datetime.fromtimestamp(NOW - 25, UTC).isoformat(),
                "intervalSeconds": 900,
                "lanes": lanes,
            }
        ),
        encoding="utf-8",
    )
    os.environ["THROTTLE_LANES_FILE"] = str(report)


def _write_summary(tmp: Path, n_rows: int = 120) -> None:
    doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
    seeds = doc["rows"]
    models = (
        "claude-opus-5-6",
        "claude-sonnet-5-5",
        "gpt-6.3-astra",
        "glm-5.4",
        "kimi-k3.2",
        "deepseek-flash",
        "mimo-v2",
    )
    rows = []
    for i in range(n_rows):
        seed = dict(seeds[i % len(seeds)])
        seed["model"] = models[i % len(models)]
        seed["output"] = 1000 + (i * 137) % 50000
        seed["role"] = "turn" if i % 9 else "compaction"
        rows.append(seed)
    doc["rows"] = rows
    doc["generated_at"] = datetime.fromtimestamp(NOW - 120, UTC).isoformat()
    doc["coverage"]["window_end"] = datetime.fromtimestamp(NOW - 120, UTC).isoformat()
    doc["coverage"]["window_start"] = datetime.fromtimestamp(NOW - 86400, UTC).isoformat()
    path = tmp / "usage-summary.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    os.environ["THROTTLE_USAGE_SUMMARY_PATH"] = str(path)


async def _setup(n_bearers: int = 24):
    import collections

    tmpdir = tempfile.TemporaryDirectory(prefix="throttler-ui-bench-")
    tmp = Path(tmpdir.name)
    cfg = tmp / "fleet-ui.yaml"
    cfg.write_text("subscriptions: []\ndefaults:\n  show_primary: true\n", encoding="utf-8")
    os.environ["FLEET_UI_CONFIG"] = str(cfg)
    fleet_ui_config.reset_cache()

    _write_report(tmp, 36)
    _write_summary(tmp, 120)

    _config.bearer_state.clear()
    _config.bearer_limiters.clear()
    accts = []
    for i in range(n_bearers):
        bid = f"{i:08x}"
        lim = FairBearerLimiter(2, "fair", bid)
        lim._queues[f"client-{i % 4}"] = collections.deque([1] * (i % 3))
        lim._rr_order = [f"client-{j}" for j in range(4)]
        _config.bearer_limiters[bid] = lim
        _config.bearer_state[bid] = {
            "inflight": i % 3,
            "queued": (i // 4) % 3,
            "served": 100 + i * 7,
            "unified": {
                "util_5h": ((10 * i) % 95) / 100.0,
                "reset_5h": NOW + 3600,
                "util_7d": ((5 * i) % 95) / 100.0,
                "reset_7d": NOW + 86400,
                "status": "allowed",
            },
            "unified_at": NOW - 15,
        }
        accts.append(
            {
                "label": f"acct-{i:02d}",
                "bearer_id": bid,
                "path": str(tmp / f"cred-{i}.json"),
                "error": None,
                "expires_at": NOW + 3600,
            }
        )
    accounts_mod.account_snapshot = lambda: accts
    accounts_mod.guard_email = lambda path: (
        f"user{Path(path).stem.split('-')[-1]}@example.invalid",
        True,
    )
    routes.time = types.SimpleNamespace(time=lambda: NOW)
    routes._accounts._endpoint_cache = {}
    routes._accounts.routing_snapshot = lambda now: []
    routes._local_admission_map = lambda bearers, now: {b["bearer_id"]: True for b in bearers}
    lanes_mod._cache = None

    app = web.Application()
    routes.attach_ui(app)
    app.cleanup_ctx.clear()
    app.on_startup.clear()
    app.on_cleanup.clear()
    return tmpdir, app


def _prepare_requests(app: web.Application) -> dict:
    return {
        "overview_page": (
            routes.overview,
            make_mocked_request("GET", "/ui", app=app),
        ),
        "overview_partial": (
            routes.overview_partial,
            make_mocked_request("GET", "/ui/overview", app=app),
        ),
        "gateway_page": (
            routes.index,
            make_mocked_request("GET", "/ui/gateway", app=app),
        ),
        "stats_partial": (
            routes.stats_partial,
            make_mocked_request("GET", "/ui/stats", app=app),
        ),
    }


async def _render(prepared: dict, target: str) -> str:
    handler, req = prepared[target]
    return (await handler(req)).text


async def _measure(runs: int) -> dict:

    tmpdir, app = await _setup()
    try:
        prepared = _prepare_requests(app)
        out = {}
        for target in TARGETS:
            for _ in range(20):
                html = await _render(prepared, target)
            wall, cpu = [], []
            for _ in range(runs):
                gc.collect()
                c0, w0 = time.thread_time(), time.perf_counter()
                html = await _render(prepared, target)
                c1, w1 = time.thread_time(), time.perf_counter()
                cpu.append((c1 - c0) * 1000.0)
                wall.append((w1 - w0) * 1000.0)

            tracemalloc.start()
            for _ in range(10):
                await _render(prepared, target)
            _, peak_b = tracemalloc.get_traced_memory()
            tracemalloc.stop()

            out[target] = {
                "runs": runs,
                "wall_p50_ms": round(_percentile(wall, 50), 4),
                "wall_p95_ms": round(_percentile(wall, 95), 4),
                "cpu_p50_ms": round(_percentile(cpu, 50), 4),
                "cpu_p95_ms": round(_percentile(cpu, 95), 4),
                "tracemalloc_peak_kb": round(peak_b / 1024.0, 1),
                "html_bytes": len(html.encode("utf-8")),
            }
        return out
    finally:
        tmpdir.cleanup()


async def _parity(source: str) -> dict:
    import copy

    tmpdir, app = await _setup()
    try:
        cand_mod = _default_presentation
        ref_mod = _load_module_from_source(
            "reference_presentation",
            "anthropic_throttle_proxy.ui",
            source,
        )

        view = await routes._collect_view(overview_at=NOW)
        view_nf = await routes._collect_view(overview_at=None)
        configs = [
            {},
            {"defaults": {"show_primary": False}},
            {"defaults": {"hidden_families": ["anthropic"]}},
            {"defaults": {"hidden_providers": ["mimo"], "hidden_subscriptions": ["acct-01"]}},
            {"defaults": {"workload": "mimo", "show_primary": False}},
        ]
        for v in (view, view_nf):
            for cfg in configs:
                before = copy.deepcopy(v)
                expected = ref_mod.apply_display(v, cfg)
                actual = cand_mod.apply_display(v, cfg)
                assert actual == expected, f"context mismatch for {cfg}"
                assert v == before, f"input mutated for {cfg}"

        html_equal = {}
        prepared = _prepare_requests(app)
        for target in TARGETS:
            routes.apply_display = ref_mod.apply_display
            expected_html = await _render(prepared, target)
            routes.apply_display = cand_mod.apply_display
            actual_html = await _render(prepared, target)
            assert actual_html == expected_html, f"rendered HTML mismatch for {target}"
            html_equal[target] = len(actual_html.encode("utf-8"))
        return {"context_parity": True, "input_unmutated": True, "html_bytes": html_equal}
    finally:
        tmpdir.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs", type=int, default=50)
    parser.add_argument("--presentation-file", type=Path, default=None)
    parser.add_argument("--parity-file", type=Path, default=None)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    if args.presentation_file:
        _install_presentation_file(args.presentation_file)
        sys.modules.pop("anthropic_throttle_proxy.ui.routes", None)
        global routes
        routes = importlib.import_module("anthropic_throttle_proxy.ui.routes")

    result = (
        asyncio.run(_parity(args.parity_file.read_text(encoding="utf-8")))
        if args.parity_file
        else asyncio.run(_measure(args.runs))
    )
    text = json.dumps(result, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
