"""Bind caller-admitted W07 evidence without I/O or an admission decision."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from .observatory_evidence import Coverage, Evidence, Scope, SourceRef, Window, pair_evidence

_AGGREGATE = "w07-aggregate-v1"
_COVERAGE = "w07-independent-coverage-v1"
_SCOPE = Scope("gateway_requests_utc:all")
_WIDTH = {"minute": 60, "hour": 3600, "day": 86400}
_MAX_BYTES = 65_536

# NEXT-WAVE-F/P3-interval-check.py::validate, supplied by trusted wiring only.
W07Validator = Callable[[dict, dict, int, str, int, int], dict]


@dataclass(frozen=True)
class OwnerCoverageProof:
    """Projection of an independently authenticated, pinned receipt from the caller.

    The caller verifies issuer/custody and that the receipt binds these exact fields.
    Constructing this DTO from a JSON claim is not proof of authority.
    """

    coverage: SourceRef
    issuer_receipt: SourceRef
    scope: Scope
    windows: tuple[Window, Window]
    bucket_unit: str
    max_source_age_seconds: int


@dataclass(frozen=True)
class CheckpointSegment:
    start_epoch: int
    end_epoch: int
    checkpoint: SourceRef


@dataclass(frozen=True)
class IntervalCoverage:
    source_cutoff_epoch: int
    segments: tuple[CheckpointSegment, ...]


@dataclass(frozen=True)
class IntervalCoverageResult:
    status: Literal["observed", "unknown", "rejected"]
    evidence: Evidence
    value: IntervalCoverage | None
    reason: str | None = None
    explanation: str | None = None


def _held(
    status: Literal["unknown", "rejected"], reason: str, explanation: str
) -> IntervalCoverageResult:
    return IntervalCoverageResult(
        status,
        Evidence(None, None, None, None, None, Coverage(status, (reason,))),
        None,
        reason,
        explanation,
    )


def _matches(payload: bytes, expected: str) -> bool:
    return (
        type(payload) is bytes
        and 0 < len(payload) <= _MAX_BYTES
        and (sha256(payload).hexdigest() == expected)
    )


def _json_object(payload: bytes) -> dict:
    def unique(items: list[tuple[str, object]]) -> dict:
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("duplicate key")
        return result

    def invalid_constant(_value: str) -> None:
        raise ValueError("non-JSON constant")

    result = json.loads(
        payload.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid_constant
    )
    if not isinstance(result, dict):
        raise ValueError("expected JSON object")
    return result


def bind_interval_coverage(
    *,
    aggregate_source: SourceRef | None,
    aggregate_bytes: bytes | None,
    coverage_bytes: bytes | None,
    checkpoint_bytes: tuple[bytes, ...] | None,
    owner_proof: OwnerCoverageProof | None,
    windows: tuple[Window, Window],
    scope: Scope,
    bucket_unit: str,
    checked_at_epoch: int,
    validate_w07: W07Validator | None,
) -> IntervalCoverageResult:
    """Return only coverage of the exact W07 pair, not a total or a quota projection.

    Checkpoint bytes follow the envelope's segment order. The caller pins the
    unmodified validator and passes the admitted N05/N06 artifact reference;
    neither the aggregate nor the checkpoint bytes confer admission here.
    """
    if scope != _SCOPE:
        return _held("rejected", "scope_mismatch", "W07 covers only global gateway requests.")
    grain = _WIDTH.get(bucket_unit)
    if (
        grain is None
        or len(windows) != 2
        or any(not w.half_open or w.grain_seconds != grain for w in windows)
        or any((w.end - w.start).total_seconds() != grain for w in windows)
        or windows[0].end != windows[1].start
        or type(checked_at_epoch) is not int
        or checked_at_epoch < 0
    ):
        return _held("rejected", "window_mismatch", "W07 needs two adjacent UTC buckets.")
    if (
        owner_proof is None
        or aggregate_source is None
        or aggregate_source.generation is None
        or aggregate_bytes is None
        or coverage_bytes is None
        or not checkpoint_bytes
        or validate_w07 is None
    ):
        return _held("unknown", "proof_unavailable", "Independent W07 evidence is unavailable.")

    window = Window(windows[0].start, windows[1].end, grain, half_open=True)
    generation = aggregate_source.generation
    cover = owner_proof.coverage
    receipt = owner_proof.issuer_receipt
    aggregate_evidence = Evidence(
        aggregate_source,
        window,
        scope,
        "output_tokens",
        "tokens",
        Coverage("unknown", ("coverage_unbound",)),
    )
    if (
        aggregate_source.kind != _AGGREGATE
        or cover.kind != _COVERAGE
        or receipt.kind in {_AGGREGATE, _COVERAGE, "w07-checkpoint"}
        or receipt.generation != generation
        or owner_proof.bucket_unit != bucket_unit
        or owner_proof.scope != scope
        or owner_proof.windows != windows
        or type(owner_proof.max_source_age_seconds) is not int
        or owner_proof.max_source_age_seconds <= 0
        or len(
            {
                aggregate_source.loaded_sha256,
                cover.loaded_sha256,
                receipt.loaded_sha256,
                generation.manifest_sha256,
            }
        )
        != 4
        or not pair_evidence(
            aggregate_evidence,
            Evidence(
                cover,
                window,
                scope,
                "output_tokens",
                "tokens",
                Coverage("unknown", ("coverage_unbound",)),
            ),
        ).compatible
    ):
        return _held("rejected", "proof_scope_mismatch", "W07 owner proof does not match the pair.")
    if not _matches(aggregate_bytes, aggregate_source.loaded_sha256) or not _matches(
        coverage_bytes, cover.loaded_sha256
    ):
        return _held("rejected", "payload_digest_mismatch", "W07 payload does not match its pin.")

    try:
        aggregate = _json_object(aggregate_bytes)
        coverage = _json_object(coverage_bytes)
        if (aggregate.get("generation"), aggregate.get("manifest_sha256")) != (
            generation.id,
            generation.manifest_sha256,
        ):
            return _held(
                "rejected", "generation_mismatch", "W07 payload generation does not match."
            )
        validated = validate_w07(
            aggregate,
            coverage,
            checked_at_epoch,
            bucket_unit,
            int(window.start.timestamp()),
            owner_proof.max_source_age_seconds,
        )
        if validated.get("status") != "PASS_AGGREGATE_RECONCILIATION_ONLY":
            raise ValueError("unexpected W07 result")
        wire_segments = coverage["segments"]
        if len(wire_segments) != len(checkpoint_bytes):
            return _held(
                "rejected", "checkpoint_set_mismatch", "W07 checkpoint set does not match."
            )
        segments = []
        pins = {
            aggregate_source.loaded_sha256,
            cover.loaded_sha256,
            receipt.loaded_sha256,
            generation.manifest_sha256,
        }
        for wire, payload in zip(wire_segments, checkpoint_bytes, strict=True):
            digest = wire["checkpoint_sha256"]
            if digest in pins or not _matches(payload, digest):
                return _held(
                    "rejected", "checkpoint_digest_mismatch", "W07 checkpoint pin mismatch."
                )
            segments.append(
                CheckpointSegment(
                    wire["start"],
                    wire["end"],
                    SourceRef("w07-checkpoint", digest, generation),
                )
            )
        refs = (cover, receipt, *dict.fromkeys(segment.checkpoint for segment in segments))
        evidence = Evidence(
            aggregate_source,
            window,
            scope,
            "output_tokens",
            "tokens",
            Coverage("complete", refs=refs),
        )
        return IntervalCoverageResult(
            "observed",
            evidence,
            IntervalCoverage(coverage["source_cutoff_epoch"], tuple(segments)),
        )
    except (AttributeError, KeyError, OverflowError, RecursionError, TypeError, ValueError):
        return _held("rejected", "w07_validation_failed", "Pinned W07 inputs failed validation.")
