"""Synthetic contract fixtures; none of these scores describe a real model."""

from __future__ import annotations

import copy
import json

import pytest

from anthropic_throttle_proxy import aa_catalog
from anthropic_throttle_proxy.aa_catalog import (
    FREE_ENDPOINT,
    SnapshotError,
    credential_status,
    fetch_snapshot,
    refresh_snapshot,
    validate_snapshot,
)


def page(number=1, total=1, model_id="fixture-model"):
    return {
        "tier": "free",
        "intelligence_index_version": 5.0,
        "pagination": {
            "page": number,
            "page_size": 1,
            "total_pages": total,
            "has_more": number < total,
        },
        "data": [
            {
                "id": model_id,
                "name": "Synthetic model (Max)",
                "slug": "fixture-max",
                "evaluations": {
                    "artificial_analysis_intelligence_index": 50,
                    "artificial_analysis_coding_index": None,
                    "artificial_analysis_agentic_index": None,
                    "fixture_capability_index": None,
                },
                "pricing": {"price_1m_input_tokens": 1, "price_1m_output_tokens": 2},
                "performance_v3": {
                    "mean_output_tokens_per_second": 100,
                    "mean_time_to_first_token_seconds": 1,
                    "mean_time_to_first_answer_token_seconds": 8,
                },
            }
        ],
    }


def test_complete_pagination_keeps_unknowns_and_does_not_guess_effort():
    calls = []

    def fetch(number):
        calls.append(number)
        return page(number, 2, f"fixture-{number}")

    snapshot = fetch_snapshot(fetch, observed_at=100)
    assert calls == [1, 2]
    assert snapshot["coverage"] == "complete"
    assert snapshot["pagination"]["pages_received"] == 2
    row = snapshot["models"][0]
    assert row["reasoning_setting"] is None  # '(Max)' in a name is not a binding
    assert row["capabilities"] == {"fixture_capability_index": None}
    assert row["pricing"]["cache_hit"] is None
    assert row["performance"]["time_to_first_token_seconds"] == 1
    assert row["performance"]["time_to_first_answer_token_seconds"] == 8


def test_short_nonfinal_page_does_not_claim_complete_catalog():
    first = page(1, 2, "fixture-first")
    first["pagination"]["page_size"] = 2
    with pytest.raises(SnapshotError, match="pagination_data_invalid"):
        fetch_snapshot(lambda _: first, observed_at=100)


def test_verified_variant_mapping_is_exact_id_only():
    binding = {
        "fixture-model": {
            "verified": True,
            "reasoning_setting": "max",
            "source": "synthetic-fixture",
        }
    }
    snapshot = fetch_snapshot(lambda _: page(), observed_at=100, variant_bindings=binding)
    assert snapshot["models"][0]["reasoning_setting"] == "max"
    assert (
        fetch_snapshot(
            lambda _: page(),
            observed_at=100,
            variant_bindings={"fixture-max": binding["fixture-model"]},
        )["models"][0]["reasoning_setting"]
        is None
    )


@pytest.mark.parametrize(
    "change,code",
    [
        (lambda p: p["pagination"].update(total_pages=3), "pagination_snapshot_changed"),
        (lambda p: p["pagination"].update(page=1), "pagination_inconsistent"),
        (lambda p: p.update(intelligence_index_version=6.0), "pagination_snapshot_changed"),
        (lambda p: p["data"][0].update(id="fixture-1"), "pagination_duplicate_model"),
    ],
)
def test_page_drift_never_publishes_partial_cache(tmp_path, change, code):
    target = tmp_path / "catalog.json"
    target.write_text('{"previous":"known-good"}')
    original = target.read_bytes()
    original_entries = set(tmp_path.iterdir())

    def fetch(number, _key):
        result = page(number, 2, f"fixture-{number}")
        if number == 2:
            change(result)
            if code == "pagination_snapshot_changed" and result["pagination"]["total_pages"] == 3:
                result["pagination"]["has_more"] = True
        return result

    with pytest.raises(SnapshotError, match=code):
        refresh_snapshot(target, env={"AA_API_KEY": "synthetic-test-key"}, transport=fetch)
    assert target.read_bytes() == original
    assert set(tmp_path.iterdir()) == original_entries


def test_transport_failure_keeps_previous_file_and_success_publishes_all(tmp_path):
    target = tmp_path / "catalog.json"
    target.write_text("old")

    def fail(number, _key):
        if number == 2:
            raise SnapshotError("api_http_429")
        return page(1, 2, "fixture-1")

    with pytest.raises(SnapshotError, match="api_http_429"):
        refresh_snapshot(target, env={"AA_API_KEY": "synthetic-test-key"}, transport=fail)
    assert target.read_text() == "old"
    snapshot = refresh_snapshot(
        target,
        env={"AA_API_KEY": "synthetic-test-key"},
        transport=lambda number, key: page(number, 2, f"fixture-{number}"),
    )
    assert json.loads(target.read_text()) == snapshot
    assert len(snapshot["models"]) == 2
    assert "synthetic-test-key" not in target.read_text()
    assert snapshot["source"]["url"] == FREE_ENDPOINT


def test_missing_credential_does_not_call_transport(tmp_path):
    def never(*_):
        pytest.fail("network must not be attempted")

    with pytest.raises(SnapshotError, match="credential_unavailable"):
        refresh_snapshot(tmp_path / "out", env={}, transport=never)
    assert not (tmp_path / "out").exists()


def test_authenticated_endpoint_does_not_follow_any_redirect(tmp_path, monkeypatch):
    requests = []

    class Connection:
        def __init__(self, host, **_):
            assert host == "artificialanalysis.ai"

        def request(self, method, path, headers):
            requests.append((method, path))

        def getresponse(self):
            return type("Response", (), {"status": 302})()

        def close(self):
            pass

    monkeypatch.setattr(aa_catalog, "HTTPSConnection", Connection)
    with pytest.raises(SnapshotError, match="api_http_302"):
        refresh_snapshot(tmp_path / "out", env={"AA_API_KEY": "synthetic-test-key"})
    assert requests == [("GET", "/api/v2/language/models/free?page=1")]
    assert not (tmp_path / "out").exists()


def test_presence_status_never_returns_value_or_reads_file_contents(tmp_path):
    path = tmp_path / "key"
    path.write_text("synthetic-secret")
    status = credential_status({}, str(path))
    assert status == {"available": True, "source": "file"}
    assert "synthetic-secret" not in json.dumps(status)
    assert credential_status({"AA_API_KEY": "synthetic-secret"}) == {
        "available": True,
        "source": "environment",
        "variable": "AA_API_KEY",
    }


def test_public_import_cannot_claim_full_api_coverage():
    snapshot = fetch_snapshot(lambda _: page(), observed_at=100)
    snapshot["source_kind"] = "public_page"
    with pytest.raises(SnapshotError, match="public_import_must_remain_partial"):
        validate_snapshot(snapshot)
    snapshot["coverage"] = "partial"
    assert validate_snapshot(snapshot) is snapshot


def test_unknown_and_nonfinite_values_are_distinct():
    data = page()
    data["data"][0]["evaluations"]["artificial_analysis_intelligence_index"] = None
    assert fetch_snapshot(lambda _: data)["models"][0]["intelligence"] is None
    data = copy.deepcopy(data)
    data["data"][0]["pricing"]["price_1m_input_tokens"] = float("nan")
    with pytest.raises(SnapshotError, match="invalid_numeric_field"):
        fetch_snapshot(lambda _: data)
