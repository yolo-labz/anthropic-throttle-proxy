"""The live capture must describe the same usage publication as the page that binds it.

Synthetic usage-summary.v1 files only; no service, network, provider or browser.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anthropic_throttle_proxy.ui import observatory as ob
from anthropic_throttle_proxy.ui import observatory_live, usage

_EXAMPLE = (
    Path(__file__).resolve().parents[1] / "specs/380-usage-panel/usage-summary.v1.example.json"
)


def _publish(target: Path, generated_at: str) -> None:
    document = json.loads(_EXAMPLE.read_text())
    document["generated_at"] = generated_at
    document["coverage"]["window_end"] = generated_at  # as_of = min(written, window end)
    staged = target.with_suffix(".next")
    staged.write_text(json.dumps(document))
    staged.replace(target)  # an atomic rotation, as the producer does


@pytest.fixture
def summary_file(tmp_path, monkeypatch):
    target = tmp_path / "usage-summary.json"
    monkeypatch.setenv(usage.ENV, str(target))
    monkeypatch.setattr(usage, "_cache", {"key": None, "result": (None, None)})
    return target


def _as_of(snapshot):
    return snapshot["freshness"]["usage-summary"]["as_of"]


def test_page_and_poll_select_the_same_publication_from_the_same_file(summary_file):
    # C1 as reported needs THROTTLE_USAGE_SUMMARY_ACCEPTED; 16b has no acceptance record.
    assert not hasattr(usage, "ACCEPTED_ENV") and not hasattr(ob, "_select")
    _publish(summary_file, "2026-11-08T23:40:00Z")
    page = ob.view({}, now=1_762_645_300.0)
    _report, polled = observatory_live._retained_sources()
    assert polled is not None and page["loaded_sha256"] == polled.loaded_sha256


async def test_page_never_reuses_a_capture_of_another_publication(summary_file):
    collector = observatory_live.LiveCollector()
    _publish(summary_file, "2026-11-08T23:40:00Z")
    first = await collector()  # a poll fills the shared 10 s capture from publication 1
    _publish(summary_file, "2026-11-08T23:50:00Z")
    bound, _error = usage._read(summary_file)  # the page admits publication 2
    assert bound is not None
    snapshot = await collector(bound)
    assert _as_of(first) != bound.generated_at.timestamp()
    assert _as_of(snapshot) == min(bound.generated_at, bound.window_end).timestamp()


async def test_same_publication_still_shares_one_capture(summary_file):
    collector = observatory_live.LiveCollector()
    _publish(summary_file, "2026-11-08T23:40:00Z")
    bound, _error = usage._read(summary_file)
    first = await collector(bound)
    assert await collector(bound) is first  # the 10 s poll budget is unchanged
    assert await collector() is first


async def test_failed_capture_does_not_publish_its_generation_or_history(summary_file, monkeypatch):
    collector = observatory_live.LiveCollector()
    _publish(summary_file, "2026-11-08T23:40:00Z")
    first = await collector()
    previous = collector.previous
    _publish(summary_file, "2026-11-08T23:50:00Z")
    bound, _error = usage._read(summary_file)
    assert bound is not None

    def fail_after_history(process, report, oauth, summary, previous, comparisons):
        comparisons.latest.clear()
        comparisons.latest[("failed",)] = ({}, {})
        raise ValueError("capture failed")

    with monkeypatch.context() as patch:
        patch.setattr(observatory_live, "assemble_live", fail_after_history)
        with pytest.raises(ValueError, match="capture failed"):
            await collector(bound)
    assert collector.cached is first and collector.previous is previous
    assert ("failed",) not in collector.comparisons.latest
    recovered = await collector(bound)
    assert _as_of(recovered) == min(bound.generated_at, bound.window_end).timestamp()
    assert await collector(bound) is recovered
