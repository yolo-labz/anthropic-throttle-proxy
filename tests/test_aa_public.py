"""Synthetic HTML tests exercise parser boundaries, not benchmark assertions."""

from __future__ import annotations

import hashlib
import json

import pytest

from anthropic_throttle_proxy import aa_public
from anthropic_throttle_proxy.aa_catalog import SnapshotError, digest
from anthropic_throttle_proxy.aa_public import (
    load_snapshot,
    official_url,
    parse_public_page,
    public_timer_units,
    refresh_public_snapshot,
)

URL = "https://artificialanalysis.ai/models/synthetic-fixture"
SPEC = {"url": URL, "model_name": "Synthetic Fixture", "efforts": ["high"]}
NOW = 1_800_000_000.0


def html(
    *, name="Synthetic Fixture", scores="80 (max), and 60 (high)", version="5.0.2", deprecated=False
):
    return (
        "<html><body><script>Synthetic Fixture scores 999 (high) "
        "on the Artificial Analysis Intelligence Index.</script>"
        "<style>Artificial Analysis Intelligence Index v9.9.9</style>"
        "<noscript>Incorrect alternative page</noscript>"
        f"<p>Artificial Analysis Intelligence Index v{version} incorporates example benchmarks.</p>"
        f"<h3>How intelligent is {name}?</h3><p>{name} scores {scores} "
        "on the Artificial Analysis Intelligence Index.</p>"
        f"<h3>What is {name} API pricing?</h3><p>{name} costs $2.50 per 1M input tokens "
        "and $8.00 per 1M output tokens.</p>"
        + ("<div>This model is deprecated.</div>" if deprecated else "")
        + "</body></html>"
    ).encode()


def config(*pages):
    return {"schema": "aa-public-refresh-config/1", "pages": list(pages) or [SPEC]}


def test_exact_visible_effort_and_raw_hash_only():
    raw = html()
    rows, version = parse_public_page(raw, SPEC, observed_at=NOW)
    assert version == "5.0.2"
    assert rows[0]["intelligence"] == 60
    assert rows[0]["reasoning_setting"] == "high"
    assert rows[0]["source"]["sha256"] == hashlib.sha256(raw).hexdigest()
    assert rows[0]["source"]["hash_scope"] == "raw_html_bytes"
    assert rows[0]["performance"]["output_tokens_per_second"] is None
    assert rows[0]["pricing"]["input"] == 2.5


@pytest.mark.parametrize("version", ["5.1", "5.0.2", "12.10"])
def test_two_and_three_part_methodology_versions_are_read(version):
    # The index moved from v5.0.2 to v5.1 on 18/12/2026; both shapes are one version.
    _, parsed = parse_public_page(html(version=version), SPEC, observed_at=NOW)
    assert parsed == version


def test_explicit_deprecation_is_retained():
    rows, _ = parse_public_page(html(deprecated=True), SPEC, observed_at=NOW)
    assert rows[0]["lifecycle"]["status"] == "deprecated"


def test_explicit_named_effort_intro_can_bind_single_faq_without_guessing():
    raw = html(scores="60").replace(
        b"</body>",
        b"<p>Synthetic Fixture (Max) scores 60 on the Artificial Analysis Intelligence Index.</p>"
        b"<p>On average, it costs $0.12 per task to evaluate Synthetic Fixture (Max) "
        b"on the Intelligence Index.</p></body>",
    )
    rows, _ = parse_public_page(raw, {**SPEC, "efforts": ["max"]}, observed_at=NOW)
    assert rows[0]["reasoning_setting"] == "max"
    assert rows[0]["benchmark_cost"]["cost_per_task_usd"] == 0.12
    with pytest.raises(SnapshotError, match="public_requested_effort_missing"):
        parse_public_page(raw, SPEC, observed_at=NOW)


@pytest.mark.parametrize(
    "bad",
    [
        "http://artificialanalysis.ai/models/synthetic-fixture",
        "https://artificialanalysis.ai.evil.invalid/models/synthetic-fixture",
        "https://other.invalid/models/synthetic-fixture",
        "https://user@artificialanalysis.ai/models/synthetic-fixture",
        "https://artificialanalysis.ai/api/v2/language/models/free",
        "https://artificialanalysis.ai/models/synthetic-fixture?redirect=other",
    ],
)
def test_fetch_surface_is_official_https_model_pages_only(bad):
    with pytest.raises(SnapshotError, match="outside_configured_official_surface"):
        official_url(bad)


def test_official_page_cannot_redirect_the_fetch_to_another_host(tmp_path, monkeypatch):
    requests = []

    class Response:
        status = 302

        def getheader(self, _):
            return "https://other.invalid/models/synthetic-fixture"

    class Connection:
        def __init__(self, host, **_):
            assert host == "artificialanalysis.ai"

        def request(self, method, path, headers):
            requests.append((method, path))

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(aa_public, "HTTPSConnection", Connection)
    with pytest.raises(SnapshotError, match="outside_configured_official_surface"):
        refresh_public_snapshot(config(), tmp_path / "out", now=NOW)
    assert requests == [("GET", "/models/synthetic-fixture")]


@pytest.mark.parametrize(
    "raw,reason",
    [
        (html(scores="80 (max)"), "public_requested_effort_missing"),
        (html(name="Similar Fixture"), "public_intelligence_faq_missing"),
        (html(scores="80 (high), and 60 (high)"), "public_effort_scores_ambiguous"),
        (html().replace(b"scores", b"achieves"), "public_intelligence_faq_missing"),
        (html().replace(b"v5.0.2", b"changed version"), "public_methodology_missing_or_ambiguous"),
        (
            html().replace(
                b"</body>", b"<p>Artificial Analysis Intelligence Index v5.1</p></body>"
            ),
            "public_methodology_missing_or_ambiguous",
        ),
    ],
)
def test_unknown_variant_or_markup_drift_is_a_typed_failure(raw, reason):
    with pytest.raises(SnapshotError, match=reason):
        parse_public_page(raw, SPEC, observed_at=NOW)


def test_all_requested_pages_publish_together_and_health_binds_content(tmp_path):
    target = tmp_path / "snapshot.json"
    other = {
        "url": "https://artificialanalysis.ai/models/second-fixture",
        "model_name": "Second Fixture",
        "efforts": ["high"],
    }
    pages = {URL: html(), other["url"]: html(name="Second Fixture")}
    snapshot = refresh_public_snapshot(
        config(SPEC, other), target, fetcher=pages.__getitem__, now=NOW
    )
    assert len(snapshot["models"]) == 2
    assert snapshot["coverage"] == "partial"
    assert snapshot["requested_pages"] == 2
    loaded = load_snapshot(target)
    assert loaded["refresh_status"]["state"] == "ok"
    assert loaded["refresh_status"]["snapshot_sha256"] == digest(snapshot)


def test_failed_second_page_retains_last_good_bytes_and_marks_hold(tmp_path):
    target = tmp_path / "snapshot.json"
    refresh_public_snapshot(config(), target, fetcher=lambda _: html(), now=NOW)
    original = target.read_bytes()
    other = {
        "url": "https://artificialanalysis.ai/models/second-fixture",
        "model_name": "Second Fixture",
        "efforts": ["high"],
    }
    pages = {
        URL: html(scores="90 (high)"),
        other["url"]: html(name="Second Fixture", scores="50 (max)"),
    }
    with pytest.raises(SnapshotError, match="public_requested_effort_missing"):
        refresh_public_snapshot(config(SPEC, other), target, fetcher=pages.__getitem__, now=NOW + 1)
    assert target.read_bytes() == original
    assert load_snapshot(target)["refresh_status"]["state"] == "failed"
    assert load_snapshot(target)["refresh_status"]["last_good_retained"] is True


def test_page_cohort_methodology_must_agree(tmp_path):
    other = {
        "url": "https://artificialanalysis.ai/models/second-fixture",
        "model_name": "Second Fixture",
        "efforts": ["high"],
    }
    pages = {URL: html(), other["url"]: html(name="Second Fixture", version="5.1.0")}
    target = tmp_path / "snapshot.json"
    with pytest.raises(SnapshotError, match="public_cohort_methodology_changed"):
        refresh_public_snapshot(config(SPEC, other), target, fetcher=pages.__getitem__, now=NOW)
    assert not target.exists()


def test_mismatched_status_and_snapshot_is_held(tmp_path):
    target = tmp_path / "snapshot.json"
    refresh_public_snapshot(config(), target, fetcher=lambda _: html(), now=NOW)
    changed = json.loads(target.read_text())
    changed["models"][0]["intelligence"] = 61
    target.write_text(json.dumps(changed))
    assert load_snapshot(target)["refresh_status"]["reason"] == "refresh_status_snapshot_mismatch"


def test_timer_is_six_hourly_and_renders_without_installing():
    units = public_timer_units(
        "/bin/python3", "/code/model-policy.py", "/config/pages.json", "/data/aa.json"
    )
    assert set(units) == {"aa-model-public-refresh.service", "aa-model-public-refresh.timer"}
    timer = units["aa-model-public-refresh.timer"].splitlines()
    assert "OnCalendar=*-*-* 00,06,12,18:00:00" in timer
    assert "RandomizedDelaySec=10min" in timer
    assert "Persistent=true" in timer
    service = units["aa-model-public-refresh.service"].splitlines()
    assert any(line.startswith("ExecStart=") and " refresh-public " in line for line in service)
    assert {"Type=oneshot", "UMask=0077", "Nice=10", "NoNewPrivileges=true"} <= set(service)
    assert not any(
        line.startswith(("MemoryMax=", "TimeoutStartSec=", "RuntimeMaxSec=")) for line in service
    )
    with pytest.raises(SnapshotError, match="timer_absolute_path_required"):
        public_timer_units("python", "/code/script", "/config/pages", "/data/aa")
