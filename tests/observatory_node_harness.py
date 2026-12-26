"""Run actual Observatory browser modules in an isolated deterministic Node harness."""

import os
import shutil
import subprocess
from pathlib import Path

SHARED_BROWSER_HELPERS = r"""
import assert from 'node:assert/strict';

export function insertHarnessNode(parent, children, node, before) {
  if (node === before) return node;
  node.remove();
  const index = before === null ? children.length : children.indexOf(before);
  assert.ok(index >= 0);
  children.splice(index, 0, node);
  node.parentNode = parent;
  return node;
}

export function durationHistogram(key, model, observedAt, overrides = {}) {
  return {key, source_key: 'gateway-process', scope: {model}, unit: 'seconds',
    generation: 'process-1', observed_at: observedAt, status: 'measured', reason: null,
    count: '5', sum_seconds: '3', buckets: [
      {upper_bound_seconds: '0.1', cumulative_count: '2'},
      {upper_bound_seconds: '1', cumulative_count: '4'},
      {upper_bound_seconds: '+Inf', cumulative_count: '5'}],
    interval: {status: 'unavailable', reason: 'No earlier compatible observation.'}, ...overrides};
}
"""


def observatory_static_source() -> Path:
    """Allow a captured source cut for test-only proposals; repo runs use their own source."""
    default = Path(__file__).resolve().parents[1] / "src/anthropic_throttle_proxy/ui/static"
    return Path(os.environ.get("THRVIZ_LIVE_DASHBOARD_STATIC", str(default)))


def run_observatory_node_case(
    tmp_path: Path,
    harness: str,
    case: str,
    *,
    modules: tuple[str, ...],
    entry_module: str,
    environment_prefix: str,
) -> None:
    """Copy exact modules, retain each harness's case protocol, and report Node failures."""
    node = shutil.which("node")
    assert node is not None, "Observatory browser-module tests require Node."
    source = observatory_static_source()
    for name in modules:
        (tmp_path / name).write_bytes((source / name).read_bytes())
    (tmp_path / "package.json").write_text('{"type":"module"}\n')
    (tmp_path / "observatory-browser-helpers.mjs").write_text(SHARED_BROWSER_HELPERS)
    (tmp_path / "observatory-harness.mjs").write_text(harness)
    result = subprocess.run(
        ["/usr/bin/env", "node", "observatory-harness.mjs"],
        cwd=tmp_path,
        env={
            "PATH": str(Path(node).parent),
            f"{environment_prefix}_MODULE": str(tmp_path / entry_module),
            f"{environment_prefix}_CASE": case,
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        timeout=60,  # Hang guard, not a performance assertion on loaded runners.
        check=False,
    )
    assert result.returncode == 0, result.stdout
