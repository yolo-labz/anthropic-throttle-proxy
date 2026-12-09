"""Evidence that provider A's failure changes provider B's behaviour today.

Slice 02 of the Throttler rebuild (per-provider isolation). Every test below
PASSES on the current tree and FAILS on a design where each provider owns its
own limiter registry, pacer, ledger queue and routing decision.

Run it from the repo (read-only; nothing is written into the checkout):

    cd /home/notroot/Documents/Code/yolo-labz/anthropic-throttle-proxy
    PYTHONPATH=src:tests python -m pytest \
        /home/notroot/.local/state/throttler-rebuild/out/test_coupling_evidence.py \
        -q -p no:cacheprovider

`python` must have aiohttp, jinja2, pyyaml, prometheus-client and pytest
(repo pyproject `dependencies` + `dev`). No network, no test in `tests/`.

The isolation fixtures are imported from the repo's own tests/conftest.py
(`proxy_admission_state`, `_isolate_retry_after_state_file`), not re-written
here: the point is to reuse the suite's proven process-global reset.
"""

from __future__ import annotations

import asyncio
import pathlib
import queue as queue_mod
import sys
import time

REPO = pathlib.Path(
    __import__("os").environ.get(
        "THROTTLER_REPO",
        "/home/notroot/Documents/Code/yolo-labz/anthropic-throttle-proxy",
    )
)
for _entry in (str(REPO), str(REPO / "tests")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import pytest

from anthropic_throttle_proxy import config, limiter, pacing, routing, usage_ledger

# The repo's fixtures, imported verbatim. autouse in tests/conftest.py; here they
# are requested explicitly because this file lives outside the suite's rootdir.
from conftest import _isolate_retry_after_state_file, proxy_admission_state

ANTHROPIC_BEARER = "anthropic-a"
SIBLING_BEARER = "kimi-b"


# ---------------------------------------------------------------------------
# Coupling 1 — one process-global burst pacer (src/anthropic_throttle_proxy/
# pacing.py:1-10, 25-39). `_dispatch_lock` + `_last_dispatch_ts` are module
# globals: every upstream POST of every provider waits its turn behind the
# previous provider's POST for `MIN_DISPATCH_GAP_S`.
# ---------------------------------------------------------------------------
def test_global_pacer_serializes_two_providers(
    proxy_admission_state, _isolate_retry_after_state_file, monkeypatch
):
    monkeypatch.setattr(config, "MIN_DISPATCH_GAP_S", 0.2)

    async def scenario() -> tuple[float, list[tuple[str, float]]]:
        pacing.set_lock(asyncio.Lock())
        # A dispatch "just happened" (the shared module global), so both calls
        # must pay a full gap each.
        monkeypatch.setattr(pacing, "_last_dispatch_ts", time.monotonic())
        marks: list[tuple[str, float]] = []

        async def dispatch(provider: str) -> None:
            await pacing._pace_dispatch()
            marks.append((provider, time.monotonic()))

        started = time.monotonic()
        await asyncio.gather(dispatch("anthropic"), dispatch("kimi"))
        return time.monotonic() - started, marks

    elapsed, marks = asyncio.run(scenario())

    # Today: 2 x 0.2 s because the lock/timestamp are shared. An isolated
    # design (one pacer per provider) ends in ~0.0 s and fails here.
    assert elapsed >= 0.3, f"pacer did not serialize two providers: {elapsed:.3f}s"
    marks.sort(key=lambda row: row[1])
    assert marks[1][1] - marks[0][1] >= 0.19


# ---------------------------------------------------------------------------
# Coupling 2 — one operator knob retunes every provider's AIMD ceiling
# (config.py:848-869 `_schedule_existing_limiter_retune`, 917-921
# `_set_max_concurrent`; limiter.py:427-432 `retune_existing_limiters` walks
# `config.bearer_limiters` — the whole registry, every provider's bearer).
# ---------------------------------------------------------------------------
def test_one_knob_retunes_every_provider_limiter(
    proxy_admission_state, _isolate_retry_after_state_file, monkeypatch
):
    monkeypatch.setattr(config, "MAX_CONCURRENT", 4)
    monkeypatch.setattr(config, "QUEUE_MODE", "off")

    async def scenario() -> tuple[int, int]:
        limiter.set_lock(asyncio.Lock())
        a = await limiter._get_bearer_limiter(ANTHROPIC_BEARER, queue_mode="off", max_concurrent=4)
        b = await limiter._get_bearer_limiter(SIBLING_BEARER, queue_mode="off", max_concurrent=4)
        assert (a.hard_max, b.hard_max) == (4, 4)
        # Tune "the Anthropic lane" only; there is no per-provider knob.
        config._set_max_concurrent(1)
        await asyncio.sleep(0.1)  # let the scheduled retune task run
        return a.hard_max, b.hard_max

    a_hard_max, b_hard_max = asyncio.run(scenario())

    # Today both collapse to 1. An isolated design leaves the Kimi limiter at 4.
    assert (a_hard_max, b_hard_max) == (1, 1), (
        f"knob did not reach both providers: anthropic={a_hard_max} kimi={b_hard_max}"
    )


# ---------------------------------------------------------------------------
# Coupling 3 — one process-global, bounded usage-ledger queue
# (usage_ledger.py:85 `_QUEUE_MAX = 4096`, 169-177 module globals
# `_queue`/`_writer`, 421-434 `_enqueue` drops on `queue.Full`). Provider A's
# burst fills the only queue; provider B's row is dropped, unrecorded.
# ---------------------------------------------------------------------------
def test_one_ledger_queue_drops_the_other_provider_row(monkeypatch):
    monkeypatch.setattr(config, "USAGE_LEDGER_MODE", "observe", raising=False)
    full = queue_mod.Queue(maxsize=2)
    full.put_nowait({"bearer": ANTHROPIC_BEARER})
    full.put_nowait({"bearer": ANTHROPIC_BEARER})
    monkeypatch.setattr(usage_ledger, "_queue", full)
    monkeypatch.setattr(usage_ledger, "_writer", object())

    dropped_before = usage_ledger.stats()["dropped"]
    usage_ledger.record(
        bearer=SIBLING_BEARER,
        model="glm-5.3",
        project=None,
        status=200,
        captured=None,
    )

    # Today: the sibling's row is counted as dropped. An isolated design (one
    # queue/writer per provider) would enqueue it and leave `dropped` alone.
    assert usage_ledger.stats()["dropped"] == dropped_before + 1


# ---------------------------------------------------------------------------
# Coupling 4 — a closed provider's role chain spills its load onto a sibling
# (routing.py:120-125 ROLE_CHAINS, 440-456 effective_chain, 459-480
# select_lane). `bulk` is deepseek -> kimi -> glm by default: DeepSeek's wall
# is served by Kimi's budget, with no client opt-in.
# ---------------------------------------------------------------------------
def test_closed_provider_spills_load_onto_a_sibling():
    now = time.time()
    state = {
        "deepseek": routing.LaneState(open=False, checked_at=now, detail="429 wall"),
        "kimi": routing.LaneState(open=True, checked_at=now),
        "glm": routing.LaneState(open=True, checked_at=now),
    }
    assert routing.select_lane("bulk", state) == "kimi"
    # The failure is invisible to the caller: same request, same 200 shape.
    state["kimi"] = routing.LaneState(open=False, checked_at=now, detail="429 wall")
    assert routing.select_lane("bulk", state) == "glm"
    # Only when EVERY sibling is closed does the caller see the truth.
    state["glm"] = routing.LaneState(open=False, checked_at=now, detail="429 wall")
    assert routing.select_lane("bulk", state) is None
