import pytest

from anthropic_throttle_proxy.ui.observatory_live_health import build_process_health

SOURCE = "fixture-gateway"


def _sample(name, value, *, observed_at=105.25, kind="gauge", labels=None, status="measured"):
    return {
        "name": name,
        "labels": {} if labels is None else labels,
        "value": value,
        "kind": kind,
        "status": status,
        "observed_at": observed_at,
        "source_key": SOURCE,
    }


def _snapshot(*samples):
    return {
        "version": "observatory-live-v1",
        "observed_at": 105.25,
        "source_key": SOURCE,
        "generation": "100.125",
        "samples": list(samples),
    }


def _rows(*, health=None, health_observed_at=104.0, snapshot=None):
    return {
        row["key"]: row
        for row in build_process_health(
            source_key=SOURCE,
            health=health,
            health_observed_at=health_observed_at,
            snapshot=snapshot,
        )
    }


def test_local_counts_keep_independent_clocks_and_do_not_claim_capacity():
    rows = _rows(
        health={
            "queue_mode": "observe",
            "inflight": 9,  # Earlier health values must not override the metric observation.
            "queued": 8,
            "served": 5,
            "upstream_retries": 0,
            "client_disconnects": 1,
            "upstream_auth_ok": True,
            "max_concurrent": 12,
            "bearers": {
                "fixture-bearer": {
                    "limiter": {
                        "queue_enabled": False,
                        "observe_enabled": True,
                        "aimd_limit": 2,
                        "drain": {"enforced": True},
                    }
                }
            },
        },
        snapshot=_snapshot(
            _sample("anthropic_proxy_start_time_seconds", "100.125"),
            _sample("anthropic_inflight", "0", observed_at=105.0),
            _sample("anthropic_queued", "0"),
        ),
    )
    assert {key: row["value"] for key, row in rows.items()} == {
        "process_start": "100.125",
        "observe_mode": "1",
        "inflight": "0",
        "queued": "0",
        "served": "5",
        "upstream_retries": "0",
        "client_disconnects": "1",
    }
    assert all(row["status"] == "measured" for row in rows.values())
    assert all(row["scope"] == {} and row["source_key"] == SOURCE for row in rows.values())
    assert rows["process_start"]["unit"] == "epoch_seconds"
    assert rows["process_start"]["observed_at"] == 105.25
    assert rows["observe_mode"]["observed_at"] == rows["served"]["observed_at"] == 104.0
    assert rows["inflight"]["observed_at"] == 105.0
    assert rows["queued"]["observed_at"] == 105.25
    assert rows["queued"]["kind"] == "gauge"
    assert rows["served"]["kind"] == "counter"
    assert "not successful inference" in rows["served"]["reason"]
    assert "not provider capacity" in rows["queued"]["reason"]
    assert "queue is disabled" in rows["observe_mode"]["reason"]
    assert "not enforced or available capacity" in rows["observe_mode"]["reason"]
    assert "fixture-bearer" not in repr(rows)


def test_health_gauges_are_valid_only_as_separately_timed_same_process_observations():
    health = {"queue_mode": "reactive", "inflight": 2, "queued": 0}
    rows = _rows(health=health, snapshot=_snapshot(_sample("anthropic_inflight", "3")))
    assert (rows["inflight"]["value"], rows["inflight"]["observed_at"]) == ("3", 105.25)
    assert (rows["queued"]["value"], rows["queued"]["observed_at"]) == ("0", 104.0)
    assert "/__throttle/health" in rows["queued"]["reason"]
    assert rows["observe_mode"]["value"] == "0"
    assert "reactive" in rows["observe_mode"]["reason"]
    assert rows["served"]["status"] == "unknown"
    assert rows["served"]["value"] is None

    rows = _rows(health=health, health_observed_at=None)
    assert rows["queued"]["value"] is None
    assert rows["queued"]["observed_at"] is None


@pytest.mark.parametrize("status", ["stale", "held", "unavailable", "error", "unknown"])
def test_non_measured_gauge_does_not_become_zero_from_health(status):
    rows = _rows(
        health={"queued": 0},
        snapshot=_snapshot(
            _sample("anthropic_queued", "7" if status == "stale" else None, status=status)
        ),
    )
    assert rows["queued"]["status"] == status
    assert rows["queued"]["value"] is None
    assert rows["queued"]["observed_at"] == 105.25


@pytest.mark.parametrize(
    ("sample", "status"),
    [
        (_sample("anthropic_queued_per_bearer", "0", labels={"bearer": "fixture"}), "unknown"),
        (_sample("anthropic_queued", "0", labels={"model": "fixture"}), "unknown"),
        (_sample("anthropic_queued", "1.25"), "error"),
        (_sample("anthropic_queued", "NaN"), "error"),
        (_sample("anthropic_queued", "-1"), "error"),
        (_sample("anthropic_queued", "1", kind="counter"), "error"),
        (_sample("anthropic_queued", "1", observed_at=105.5), "error"),
        (_sample("anthropic_queued", "1", observed_at=None), "unknown"),
        ({**_sample("anthropic_queued", "1"), "source_key": "different-gateway"}, "error"),
    ],
)
def test_only_exact_unlabelled_gauges_with_valid_source_values_and_clocks(sample, status):
    row = _rows(snapshot=_snapshot(sample))["queued"]
    assert row["status"] == status
    assert row["value"] is None
    assert row["scope"] == {}
    assert row["source_key"] == SOURCE


def test_duplicate_and_cross_process_metrics_are_not_selected():
    queued = _sample("anthropic_queued", "0")
    assert _rows(snapshot=_snapshot(queued, queued))["queued"]["status"] == "error"
    snapshot = {**_snapshot(queued), "source_key": "different-gateway"}
    assert _rows(health={"queued": 0}, snapshot=snapshot)["queued"]["status"] == "error"


def test_reused_process_key_does_not_bind_health_or_gauge_before_restart():
    rows = _rows(
        health={"served": 22, "queue_mode": "observe"},
        health_observed_at=103.0,
        snapshot=_snapshot(
            _sample("anthropic_proxy_start_time_seconds", "104.75"),
            _sample("anthropic_queued", "9", observed_at=104.0),
            _sample("anthropic_inflight", "0"),
        ),
    )
    assert rows["process_start"]["value"] == "104.75"
    assert rows["inflight"]["value"] == "0"
    for key in ("queued", "served", "observe_mode"):
        assert rows[key]["status"] == "error"
        assert rows[key]["value"] is None
        assert "predates this process generation" in rows[key]["reason"]


@pytest.mark.parametrize(("start", "status"), [("0", "unknown"), ("106", "error")])
def test_unset_or_future_process_start_is_not_a_generation(start, status):
    row = _rows(snapshot=_snapshot(_sample("anthropic_proxy_start_time_seconds", start)))[
        "process_start"
    ]
    assert (row["value"], row["status"]) == (None, status)


def test_unrecognized_mode_and_noninteger_health_counters_do_not_leak_payload():
    rows = _rows(health={"queue_mode": "fixture-untrusted", "served": True, "upstream_retries": -1})
    for key in ("observe_mode", "served", "upstream_retries"):
        assert (rows[key]["status"], rows[key]["value"]) == ("error", None)
    assert "fixture-untrusted" not in repr(rows)
    assert (rows["client_disconnects"]["status"], rows["client_disconnects"]["value"]) == (
        "unknown",
        None,
    )
