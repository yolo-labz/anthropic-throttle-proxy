import json
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from unittest.mock import Mock

import pytest

from anthropic_throttle_proxy.ui.observatory_evidence import (
    Generation,
    Scope,
    SourceRef,
    Window,
)
from anthropic_throttle_proxy.ui.observatory_interval_coverage import (
    OwnerCoverageProof,
    bind_interval_coverage,
)

START = 1_767_225_600  # Synthetic [00:00, 00:02) UTC.
SCOPE = Scope("gateway_requests_utc:all")
GENERATION = Generation("fixture-warehouse", "fixture-generation", "a" * 64)


def digest(payload):
    return sha256(payload).hexdigest()


def encode(value):
    return json.dumps(value).encode()


def window(start, end):
    return Window(
        datetime.fromtimestamp(start, UTC), datetime.fromtimestamp(end, UTC), 60, half_open=True
    )


def synthetic_inputs(validator):
    windows = (window(START, START + 60), window(START + 60, START + 120))
    common = dict(
        generation=GENERATION.id,
        manifest_sha256=GENERATION.manifest_sha256,
        unit="minute",
        population=SCOPE.population,
    )
    aggregate = encode(
        dict(
            schema="w07-aggregate-v1",
            **common,
            generated_at_epoch=START + 130,
            unplaced_observed_rows=0,
            buckets=[
                {
                    "start": START,
                    "observed_rows": 1,
                    "output_tokens_observed_rows": 0,
                    "output_tokens_observed_sum": None,
                },
                {
                    "start": START + 60,
                    "observed_rows": 1,
                    "output_tokens_observed_rows": 1,
                    "output_tokens_observed_sum": 0,
                },
            ],
        )
    )
    checkpoints = (b"synthetic checkpoint one", b"synthetic checkpoint two")
    coverage = encode(
        dict(
            schema="w07-independent-coverage-v1",
            **common,
            source_cutoff_epoch=START + 124,
            segments=[
                {
                    "start": START + i * 60,
                    "end": START + (i + 1) * 60,
                    "complete": True,
                    "checkpoint_sha256": digest(checkpoint),
                }
                for i, checkpoint in enumerate(checkpoints)
            ],
        )
    )
    return dict(
        aggregate_source=SourceRef("w07-aggregate-v1", digest(aggregate), GENERATION),
        aggregate_bytes=aggregate,
        coverage_bytes=coverage,
        checkpoint_bytes=checkpoints,
        owner_proof=OwnerCoverageProof(
            coverage=SourceRef("w07-independent-coverage-v1", digest(coverage), GENERATION),
            issuer_receipt=SourceRef("w07-owner-receipt", "b" * 64, GENERATION),
            scope=SCOPE,
            windows=windows,
            bucket_unit="minute",
            max_source_age_seconds=40,
        ),
        windows=windows,
        scope=SCOPE,
        bucket_unit="minute",
        checked_at_epoch=START + 140,
        validate_w07=validator,
    )


@pytest.fixture
def inputs():
    return synthetic_inputs(Mock(return_value={"status": "PASS_AGGREGATE_RECONCILIATION_ONLY"}))


def assert_covered(result):
    assert result.status == "observed"
    assert result.reason is None
    assert result.evidence.scope == SCOPE
    assert result.evidence.coverage.state == "complete"
    assert result.value is not None
    assert result.value.source_cutoff_epoch == START + 124  # Not generated_at or check time.
    assert [
        (s.start_epoch, s.end_epoch, s.checkpoint.loaded_sha256) for s in result.value.segments
    ] == [
        (START, START + 60, digest(b"synthetic checkpoint one")),
        (START + 60, START + 120, digest(b"synthetic checkpoint two")),
    ]


def test_binds_checkpoint_cutoff_to_the_two_windows_without_using_totals(inputs):
    assert_covered(bind_interval_coverage(**inputs))
    aggregate, coverage, now, unit, start, max_age = inputs["validate_w07"].call_args.args
    assert aggregate["buckets"][0]["output_tokens_observed_sum"] is None
    assert aggregate["buckets"][1]["output_tokens_observed_sum"] == 0
    assert coverage["source_cutoff_epoch"] == START + 124
    assert (now, unit, start, max_age) == (START + 140, "minute", START, 40)


@pytest.mark.parametrize(
    "missing", ["owner_proof", "coverage_bytes", "checkpoint_bytes", "validate_w07"]
)
def test_missing_proof_stays_unknown(inputs, missing):
    inputs[missing] = None
    result = bind_interval_coverage(**inputs)
    assert result.status == result.evidence.coverage.state == "unknown"
    assert result.value is None and result.evidence.coverage.refs == ()


@pytest.mark.parametrize(
    "scope", [Scope("native_calls_utc:all"), Scope(SCOPE.population, (("model", "fixture"),))]
)
def test_does_not_project_global_coverage_onto_other_scopes(inputs, scope):
    result = bind_interval_coverage(**(inputs | {"scope": scope}))
    assert result.status == result.evidence.coverage.state == "rejected"
    assert result.value is None and result.evidence.scope is None
    inputs["validate_w07"].assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"authority": "fixture-different-owner"},
        {"id": "fixture-different-generation"},
        {"manifest_sha256": "c" * 64},
    ],
)
def test_proof_is_not_reused_under_a_different_generation(inputs, change):
    source = replace(inputs["aggregate_source"], generation=replace(GENERATION, **change))
    result = bind_interval_coverage(**(inputs | {"aggregate_source": source}))
    assert result.status == "rejected" and result.value is None
    inputs["validate_w07"].assert_not_called()


@pytest.mark.parametrize("key", ["aggregate_bytes", "coverage_bytes"])
def test_same_semantics_different_loaded_bytes_rejected(inputs, key):
    result = bind_interval_coverage(**(inputs | {key: inputs[key] + b" "}))
    assert result.status == "rejected" and result.value is None
    inputs["validate_w07"].assert_not_called()


def test_substituted_checkpoint_bytes_do_not_bind(inputs):
    first, second = inputs["checkpoint_bytes"]
    result = bind_interval_coverage(**(inputs | {"checkpoint_bytes": (second, first)}))
    assert result.status == "rejected" and result.value is None
    assert result.reason == "checkpoint_digest_mismatch"


def test_selecting_a_different_aligned_pair_requires_its_own_proof(inputs):
    pair = (window(START + 60, START + 120), window(START + 120, START + 180))
    result = bind_interval_coverage(**(inputs | {"windows": pair}))
    assert result.status == "rejected" and result.value is None
    inputs["validate_w07"].assert_not_called()


def test_validator_hold_does_not_leak_values_or_private_reason(inputs):
    inputs["validate_w07"].side_effect = ValueError("fixture-private-producer-details")
    result = bind_interval_coverage(**inputs)
    assert result.status == result.evidence.coverage.state == "rejected"
    assert result.value is None and result.reason == "w07_validation_failed"
    assert "fixture-private" not in repr(result)
