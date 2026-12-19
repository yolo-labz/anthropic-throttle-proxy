"""THRVIZ-033 input: admitted 7d quota history from the gateway's own meter log.

Every rule that withholds history has its own test. Clocks are injected, nothing
sleeps and no real home directory or gateway is read.
"""

import json
from datetime import UTC, datetime

import pytest
from quota_meter_fixture import RESET, T0, now_after, rising, row, write

from anthropic_throttle_proxy import meter_recorder
from anthropic_throttle_proxy.ui import observatory_quota_inputs as quota
from anthropic_throttle_proxy.ui.observatory_forecast import MAX_SAMPLES, estimate_exhaustion
from anthropic_throttle_proxy.ui.routes import OBSERVATORY_INPUTS, ObservatoryInputs


def provider(tmp_path, rows, *, now=None, tail=b"", account=quota.source_local_account):
    path = tmp_path / "quota-meter.jsonl"
    write(path, rows, tail=tail)
    clock = now if now is not None else now_after(rows)
    return quota.QuotaHistoryProvider(clock=lambda: clock, path=path, account=account), path


def stable(bearer):
    return {"kind": "stable", "namespace": "meter-accounts", "account_key": bearer}


def reason(tmp_path, rows, **kw):
    history, freshness, policy = provider(tmp_path, rows, **kw)[0].read()
    assert history["status"] != "observed" and history["value"] is None
    assert freshness is None and policy is None
    return history["status"], history["reason"]["code"]


def test_valid_segment_maps_to_observed_with_the_right_snapshots(tmp_path):
    rows = rising(130)
    history, freshness, policy = provider(tmp_path, rows)[0].read()
    assert (history["status"], history["reason"]) == ("observed", None)
    samples = history["value"]
    used = [s["snapshot"]["used"] for s in samples]
    assert used == sorted(set(used)) and used[-1] == round(rows[-1]["util_7d"] * 100, 6)
    first = samples[0]["snapshot"]
    assert first["constraint_kind"] == "subscription-window"
    assert first["native_meter_key"] == ("quota-meter", "subscription_7d_used", "7d")
    assert first["account_scope"] == {
        "kind": "source_local",
        "producer_scope": meter_recorder.PRODUCER_REVISION,
        "native_key": "b1",
    }
    assert (first["unit"], first["limit"], first["remaining"]) == ("percent", 100, None)
    assert first["observed_reset_at"] == datetime.fromtimestamp(RESET, UTC)
    assert history["evidence"].coverage.state == "complete"
    newest = rows[-1]["sampled_at"]
    assert samples[-1]["snapshot"]["observed_at"] == datetime.fromtimestamp(newest, UTC)
    assert freshness["observed_at"] == newest
    assert freshness["published_at"] == newest + 3
    assert freshness["max_age_s"] == quota.MAX_AGE_S
    assert policy.max_horizon_s == RESET - newest
    assert policy.min_span_s == 3600
    assert policy.max_gap_s >= 300


def test_thinning_keeps_only_real_rows_the_last_of_each_lower_level(tmp_path):
    rows = rising(130)
    history = provider(tmp_path, rows)[0].read()[0]
    logged = {datetime.fromtimestamp(r["sampled_at"], UTC): r for r in rows}
    kept = [s["snapshot"] for s in history["value"]]
    for snap in kept:
        assert round(logged[snap["observed_at"]]["util_7d"] * 100, 6) == snap["used"]
    for snap in kept[:-1]:
        later = [
            r
            for r in rows
            if r["sampled_at"] > logged[snap["observed_at"]]["sampled_at"]
            and r["util_7d"] == logged[snap["observed_at"]]["util_7d"]
        ]
        assert not later  # nothing of that level follows: it is the level's last row
    assert len(kept) <= MAX_SAMPLES


def test_dense_cadence_stays_within_the_projector_sample_bound(tmp_path):
    rows = [row(T0 + 5 * i, round(0.10 + 0.01 * (i // 20), 2)) for i in range(1400)]
    history = provider(tmp_path, rows)[0].read()[0]
    assert history["status"] == "observed" and len(history["value"]) <= MAX_SAMPLES


def test_flat_series_keeps_three_real_rows_and_projects_no_depletion(tmp_path):
    rows = [row(T0 + 60 * i, 0.40) for i in range(130)]
    history, freshness, policy = provider(tmp_path, rows, account=stable)[0].read()
    assert len(history["value"]) == 3
    result = estimate_exhaustion(history, freshness=freshness, policy=policy)
    assert (result.state, result.reason) == ("no_depletion", "flat_observed_series")


def test_default_source_local_scope_is_not_promoted_by_the_projector(tmp_path):
    history, freshness, policy = provider(tmp_path, rising(130))[0].read()
    result = estimate_exhaustion(history, freshness=freshness, policy=policy)
    assert (result.state, result.reason) == ("unknown", "account_scope_unbound")


def test_admitted_stable_account_reaches_a_bounded_estimate(tmp_path):
    history, freshness, policy = provider(tmp_path, rising(130, base=0.10), account=stable)[
        0
    ].read()
    result = estimate_exhaustion(history, freshness=freshness, policy=policy)
    assert result.state == "estimated", result.reason
    # 1 point per 2 min, 74 used so 26 left: about 26 * 120 s.
    assert 2800 < result.estimate.eta_after_observation_s < 3400
    assert result.estimate.sample_count == len(history["value"])


def test_multiple_accounts_inside_the_segment_is_rejected(tmp_path):
    rows = rising(130)
    rows.insert(100, row(rows[99]["sampled_at"] + 1, 0.5, bearer="other"))
    assert reason(tmp_path, rows) == ("rejected", "multiple_accounts")


def test_window_reset_inside_the_segment_is_rejected(tmp_path):
    rows = rising(130)
    rows[100:] = [r | {"reset_7d": RESET + 604800} for r in rows[100:]]
    assert reason(tmp_path, rows) == ("rejected", "window_reset")


def test_gap_above_max_gap_is_withheld_as_unknown(tmp_path):
    rows = rising(130)
    del rows[100:105]  # 360 s between two kept rows
    assert reason(tmp_path, rows) == ("unknown", "observation_gap")


def test_gap_exactly_at_the_bound_still_counts_as_continuous(tmp_path):
    rows = rising(130)
    del rows[100:104]  # 300 s step
    history = provider(tmp_path, rows)[0].read()[0]
    assert history["status"] == "observed"


def test_old_gap_before_a_clean_hour_does_not_hide_the_current_series(tmp_path):
    rows = rising(70, start=60)
    rows = rising(10) + rows  # a 50 min hole, then 70 clean minutes
    history = provider(tmp_path, rows)[0].read()[0]
    assert history["status"] == "observed"


def test_duplicate_sample_row_is_rejected(tmp_path):
    rows = rising(130)
    rows[110] = rows[110] | {"duplicate_sample": True}
    assert reason(tmp_path, rows) == ("rejected", "duplicate_sample")


def test_unknown_duplicate_flag_is_not_evidence_of_a_fresh_sample(tmp_path):
    rows = rising(130)
    rows[110] = rows[110] | {"duplicate_sample": None}
    assert reason(tmp_path, rows) == ("rejected", "duplicate_sample")


def test_projected_sample_is_rejected(tmp_path):
    rows = rising(130)
    rows[110] = rows[110] | {"measured_or_projected": "projected"}
    assert reason(tmp_path, rows) == ("rejected", "sample_not_measured")


@pytest.mark.parametrize("value", [None, "provider_clock", "unknown"])
def test_unknown_clock_authority_is_rejected(tmp_path, value):
    rows = rising(130)
    rows[110] = rows[110] | {"clock_authority": value}
    assert reason(tmp_path, rows) == ("rejected", "clock_authority")


@pytest.mark.parametrize("value", [None, "meter_recorder.v1", "meter_recorder.v3"])
def test_other_producer_revision_is_rejected(tmp_path, value):
    rows = rising(130)
    rows[110] = rows[110] | {"producer_revision": value}
    assert reason(tmp_path, rows) == ("rejected", "producer_revision")


def test_pre_provenance_rows_are_never_read_as_clean(tmp_path):
    rows = [
        {k: v for k, v in r.items() if k not in meter_recorder.PROVENANCE_FIELDS}
        for r in rising(130)
    ]
    assert reason(tmp_path, rows) == ("rejected", "producer_revision")


def test_newest_sample_older_than_max_age_is_stale(tmp_path):
    rows = rising(130)
    assert reason(tmp_path, rows, now=rows[-1]["sampled_at"] + 300) == ("unknown", "stale_history")


def test_newest_sample_just_inside_max_age_is_served(tmp_path):
    rows = rising(130)
    pv, _ = provider(tmp_path, rows, now=rows[-1]["sampled_at"] + 299.9)
    assert pv.read()[0]["status"] == "observed"


def test_utilization_fall_with_the_same_reset_is_rejected(tmp_path):
    rows = rising(130)
    rows[105:] = [r | {"util_7d": round(r["util_7d"] - 0.10, 2)} for r in rows[105:]]
    assert reason(tmp_path, rows) == ("rejected", "utilization_fell")


def test_recalibration_event_is_named_when_the_row_says_so(tmp_path):
    rows = rising(130)
    rows[105:] = [r | {"util_7d": round(r["util_7d"] - 0.10, 2)} for r in rows[105:]]
    rows[105] = rows[105] | {"event_7d": "recalibration"}
    assert reason(tmp_path, rows) == ("rejected", "recalibration")


def test_out_of_order_sample_times_are_rejected(tmp_path):
    rows = rising(130)
    rows[105], rows[106] = rows[106], rows[105]
    assert reason(tmp_path, rows)[1] in {"non_monotone_time", "observation_gap"}


def test_short_series_reports_insufficient_fit_span(tmp_path):
    assert reason(tmp_path, rising(40)) == ("unknown", "insufficient_fit_span")


def test_too_few_distinct_levels_reports_insufficient_observations(tmp_path):
    rows = [row(T0 + 60 * i, 0.30 if i < 100 else 0.31) for i in range(130)]
    assert reason(tmp_path, rows) == ("unknown", "insufficient_observations")


def test_reset_in_the_past_is_rejected(tmp_path):
    rows = rising(130, reset=T0 + 60)
    assert reason(tmp_path, rows) == ("rejected", "reset_boundary")


def test_malformed_row_values_are_rejected_not_coerced(tmp_path):
    rows = rising(130)
    rows[-1] = rows[-1] | {"util_7d": 1.5}
    assert reason(tmp_path, rows) == ("rejected", "invalid_meter_row")


def test_missing_log_is_missing(tmp_path):
    pv = quota.QuotaHistoryProvider(clock=lambda: T0, path=tmp_path / "absent.jsonl")
    history = pv.read()[0]
    assert (history["status"], history["reason"]["code"]) == ("missing", "meter_history_absent")


def test_disabled_meter_log_is_reported(monkeypatch):
    monkeypatch.setenv("THROTTLE_METER_LOG", "off")
    history = quota.QuotaHistoryProvider(clock=lambda: T0).read()[0]
    assert (history["status"], history["reason"]["code"]) == ("missing", "meter_log_disabled")


def test_rotated_generation_is_merged_in_order(tmp_path):
    rows = rising(130)
    path = tmp_path / "quota-meter.jsonl"
    write(path.with_name("quota-meter.jsonl.1"), rows[:80])
    write(path, rows[80:])
    pv = quota.QuotaHistoryProvider(clock=lambda: now_after(rows), path=path)
    history = pv.read()[0]
    assert history["status"] == "observed"
    assert history["value"][0]["snapshot"]["observed_at"] < datetime.fromtimestamp(
        rows[80]["sampled_at"], UTC
    )


def test_current_generation_alone_is_too_short_after_rotation(tmp_path):
    rows = rising(130)
    path = tmp_path / "quota-meter.jsonl"
    write(path, rows[80:])
    pv = quota.QuotaHistoryProvider(clock=lambda: now_after(rows), path=path)
    assert pv.read()[0]["reason"]["code"] == "insufficient_fit_span"


def test_torn_last_line_is_ignored(tmp_path):
    rows = rising(130)
    pv, _ = provider(tmp_path, rows, now=rows[-1]["sampled_at"] + 5, tail=b'{"bearer":"b1","samp')
    history = pv.read()[0]
    assert history["status"] == "observed"
    assert history["value"][-1]["snapshot"]["observed_at"] == datetime.fromtimestamp(
        rows[-1]["sampled_at"], UTC
    )


def test_read_is_bounded_to_the_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(quota, "READ_BYTES", 8 * 1024)
    pv, _ = provider(tmp_path, rising(130))
    # 8 KiB holds ~25 rows: far less than the hour, so history is withheld, not guessed.
    assert pv.read()[0]["reason"]["code"] == "insufficient_fit_span"


def test_cache_is_keyed_on_stat_and_recomputes_only_on_change(tmp_path, monkeypatch):
    rows = rising(131)
    pv, path = provider(tmp_path, rows[:130])
    calls = []
    real = quota._analyze
    monkeypatch.setattr(quota, "_analyze", lambda *a: calls.append(1) or real(*a))
    pv.read()
    pv.read()
    assert len(calls) == 1
    with path.open("ab") as fh:
        fh.write(json.dumps(rows[130], separators=(",", ":")).encode() + b"\n")
    pv._clock = lambda: now_after(rows)
    pv.read()
    assert len(calls) == 2


def test_clock_moving_on_still_applies_freshness_without_rereading(tmp_path, monkeypatch):
    rows = rising(130)
    pv, _ = provider(tmp_path, rows)
    calls = []
    real = quota._analyze
    monkeypatch.setattr(quota, "_analyze", lambda *a: calls.append(1) or real(*a))
    assert pv.read()[0]["status"] == "observed"
    pv._clock = lambda: rows[-1]["sampled_at"] + 900
    assert pv.read()[0]["reason"]["code"] == "stale_history"
    assert len(calls) == 1


class _App(dict):
    pass


@pytest.mark.parametrize("value", ["off", "0", "", "  off "])
def test_switch_off_leaves_the_resolver_chain_untouched(monkeypatch, value):
    monkeypatch.setenv(quota.ENV, value)
    sentinel = object()
    app = _App({OBSERVATORY_INPUTS: sentinel})
    quota.attach_quota_history(app)
    assert app[OBSERVATORY_INPUTS] is sentinel
    bare = _App()
    quota.attach_quota_history(bare)
    assert OBSERVATORY_INPUTS not in bare


def test_switch_unset_wraps_the_resolver(monkeypatch):
    monkeypatch.delenv(quota.ENV, raising=False)
    app = _App()
    quota.attach_quota_history(app)
    assert callable(app[OBSERVATORY_INPUTS])


def test_wrapper_adds_only_its_fields_and_keeps_the_wrapped_ones(tmp_path):
    rows = rising(130)
    pv, _ = provider(tmp_path, rows)
    health = {"scope": "x", "now": 1.0, "evidence": {}, "max_age_s": {}}
    resolve = quota.make_quota_resolver(lambda _s=None: ObservatoryInputs(health=health), pv)
    out = resolve({})
    assert out.health is health
    assert out.quota_history["status"] == "observed"
    assert out.quota_freshness is not None and out.forecast_policy is not None
    assert out.workspace is None and out.timeline is None and out.estimate is None


def test_wrapper_does_not_overwrite_fields_another_resolver_supplied(tmp_path):
    pv, _ = provider(tmp_path, rising(130))
    preset = {"status": "missing", "value": None, "evidence": None, "reason": None}
    resolve = quota.make_quota_resolver(lambda _s=None: ObservatoryInputs(quota_history=preset), pv)
    assert resolve({}).quota_history is preset


def test_wrapper_without_a_wrapped_resolver_starts_from_empty_inputs(tmp_path):
    pv, _ = provider(tmp_path, rising(130))
    out = quota.make_quota_resolver(None, pv)({})
    assert out.health is None and out.quota_history is not None


def test_provider_failure_is_contained_and_fails_closed(tmp_path):
    class Broken:
        def read(self):
            raise OSError("disk gone")

    out = quota.make_quota_resolver(None, Broken())({})
    assert (out.quota_history["status"], out.quota_history["reason"]["code"]) == (
        "rejected",
        "quota_provider_error",
    )
    assert out.quota_freshness is None and out.forecast_policy is None
    result = estimate_exhaustion(
        out.quota_history, freshness=out.quota_freshness, policy=out.forecast_policy
    )
    assert result.state == "unknown" and result.reason == "quota_provider_error"


def test_main_wires_the_wrapper_between_health_and_ui():
    import inspect

    from anthropic_throttle_proxy import proxy

    source = inspect.getsource(proxy.main)
    order = [
        source.index(text)
        for text in ("attach_process_health(app)", "attach_quota_history(app)", "attach_ui(app)")
    ]
    assert order == sorted(order)
