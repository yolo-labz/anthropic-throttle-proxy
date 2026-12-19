#!/usr/bin/env python3
"""Measured render baseline for the real Observatory page (THRVIZ-035).

Renders ``observatory.html`` through the same owned-file pipeline as
``tests/observatory_preview.py``: the real ``usage_summary`` parser,
``ui.observatory.build_view`` and the real Jinja template over the labelled
synthetic fixture at its declared ``many`` bound (20 providers x 2 models =
40 rows, long model names). No service, network, credential or production
write is touched.

Each timed run covers the request-time work: ``build_view`` plus the template
render. Static asset URLs stay as served (``/ui/static/...``); the preview's
``file://`` rewrite is a standalone-file device and is not production HTML.
The synthetic bound label is passed to the template so the rendered page
visibly marks its data as synthetic.

Prints exactly one JSON object on stdout with keys ``runs``, ``p50_ms``,
``p95_ms``, ``html_bytes``, ``peak_rss_kb``, ``revision`` and ``bounds``.
"""

from __future__ import annotations

import json
import math
import resource
import subprocess
import time
from pathlib import Path

import jinja2

from anthropic_throttle_proxy import usage_summary as us
from anthropic_throttle_proxy.ui import observatory as ob
from anthropic_throttle_proxy.ui import routes

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "specs/380-usage-panel/usage-summary.v1.example.json"
RUNS = 30
SCENARIO = "many"
PROVIDERS = 20
MODELS_PER_PROVIDER = 2
LABEL = f"SYNTHETIC FIXTURE · observatory-v1/{SCENARIO}"
BOUNDS = (
    f"synthetic fixture observatory-v1/{SCENARIO}: "
    f"{PROVIDERS} providers x {MODELS_PER_PROVIDER} models = "
    f"{PROVIDERS * MODELS_PER_PROVIDER} rows, long names; "
    "specs/380-usage-panel/usage-summary.v1.example.json; in-process, no service or network"
)


def _many_source() -> us.Summary:
    """Fixture rows expanded to the declared many bound: 20 x 2 long-named rows."""
    doc = json.loads(FIXTURE.read_text())
    seed = doc["rows"][0]
    doc["rows"] = [
        {
            **seed,
            "provider": f"provider-{index:02}",
            "model": f"model-{model}-" + "long-name-" * 7,
            "cache_read": 500000 * (index + 1),
            "pane": None,
        }
        for index in range(PROVIDERS)
        for model in range(MODELS_PER_PROVIDER)
    ]
    return us.parse(doc)


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    index = max(0, math.ceil(pct / 100 * len(ordered)) - 1)
    return ordered[index]


def _revision() -> str:
    # Static command only; /bin/sh is available on NixOS and the CI runner.
    return subprocess.check_output(
        ["/bin/sh", "-c", "git rev-parse HEAD"], cwd=ROOT, text=True
    ).strip()


def main() -> None:
    source = _many_source()
    now = source.generated_at.timestamp() + 30
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(routes._TEMPLATES)),
        autoescape=True,
        undefined=jinja2.StrictUndefined,
    )
    template = env.get_template("observatory.html")

    def render() -> str:
        view = ob.build_view(source, {}, now=now)
        return template.render(
            ob=view,
            measures=ob.MEASURES,
            roles=ob.ROLES,
            columns=ob.COLUMNS,
            asset_v=routes._ASSET_V,
            preview_label=LABEL,
        )

    html = render()  # warm template view caches; not timed or counted
    if LABEL not in html:
        raise SystemExit("synthetic bound label missing from rendered page")

    timings_ms: list[float] = []
    for _ in range(RUNS):
        start = time.perf_counter()
        html = render()
        timings_ms.append((time.perf_counter() - start) * 1000.0)

    print(
        json.dumps(
            {
                "runs": RUNS,
                "p50_ms": round(_percentile(timings_ms, 50), 3),
                "p95_ms": round(_percentile(timings_ms, 95), 3),
                "html_bytes": len(html.encode("utf-8")),
                "peak_rss_kb": int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss),
                "revision": _revision(),
                "bounds": BOUNDS,
            }
        )
    )


if __name__ == "__main__":
    main()
