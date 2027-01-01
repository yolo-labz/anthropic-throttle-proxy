"""Admitted 7d quota history for the Observatory exhaustion forecast (THRVIZ-033 input).

This is the producer boundary ``observatory_forecast`` asks for: it reads the
gateway's own ``quota-meter.jsonl`` (``meter_recorder.v2``) and either supplies one
continuous, single-credential, fixed-window series or withholds history with a
specific reason. Nothing is interpolated, nothing is guessed, and a doubtful
case is never "observed".

Segment choice. Starting from the newest row, walk back through the merged
``path.1`` + ``path`` tail while every full-rate row is clean: same bearer, same
``reset_7d``, ``meter_recorder.v2`` / measured / non-duplicate / known clock, strictly
increasing ``sampled_at`` with no gap above ``MAX_GAP_S``, utilization never falling,
and no further back than ``LOOKBACK_S``. Continuity is proven at that full rate.

Thinning. The meter publishes two decimals, so adjacent minute rows are mostly
equal and the projector requires every adjacent burn to be positive. The kept
series is therefore the newest real row plus the LAST real row of each strictly
lower utilization level before it. Every kept row is an actual logged row. A run
with a single level keeps its oldest, middle and newest rows (flat series).

Account scope. The series' bearer id is looked up NOW in the gateway's own account
registry (``accounts.bearer_labels``: configured ``THROTTLE_ACCOUNT_CRED_PATHS``
labels, only for an id claimed by exactly one label). A single label gives a
``stable`` scope (fixed namespace, the operator alias as key); anything else
(no label, two labels, empty registry as on the central tier, a lookup that
raises) stays ``source_local``, which the projector never promotes, so the page
says "account scope unbound". The run already ends at another bearer, so the one
bearer id holds for every kept row.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import math
import os
import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, cast

from .. import accounts, meter_recorder
from ..metrics import M_OBSERVATORY_PROVIDER_ERRORS
from .observatory_evidence import Coverage, Evidence, Generation, Scope, SourceRef, Window
from .observatory_forecast import (
    ForecastPolicy,
    FreshnessInput,
    QuotaHistoryResult,
    QuotaHistorySample,
    QuotaSnapshot,
)

log = logging.getLogger(__name__)

ENV = "THROTTLE_QUOTA_HISTORY"
MIN_SPAN_S = 3600.0
MAX_GAP_S = 300.0
MAX_AGE_S = 300.0
LOOKBACK_S = 7200.0
READ_BYTES = 512 * 1024
POPULATION = "quota_meter_7d"
MEASURE = "subscription_7d_used"
UNIT = "percent"
METER_KEY = ("quota-meter", MEASURE, "7d")
_DIGEST = "sha256"
NAMESPACE = "throttler-gateway-accounts"
_ALIAS = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/+-]{0,95}")

# Contradicted evidence is rejected; merely insufficient evidence is unknown.
_REJECTED = frozenset(
    {
        "multiple_accounts",
        "window_reset",
        "utilization_fell",
        "recalibration",
        "non_monotone_time",
        "producer_revision",
        "clock_authority",
        "duplicate_sample",
        "sample_not_measured",
        "invalid_meter_row",
        "reset_boundary",
    }
)
AccountMapper = Callable[[str], Mapping[str, str]]


def enabled() -> bool:
    """The ``state_paths`` switch convention: unset is on; ``off``, ``0`` or empty is off."""
    raw = os.environ.get(ENV)
    return raw is None or raw.strip() not in ("", "off", "0")


def source_local_account(bearer: str) -> Mapping[str, str]:
    return {
        "kind": "source_local",
        "producer_scope": meter_recorder.PRODUCER_REVISION,
        "native_key": bearer,
    }


def registry_label(bearer: str) -> str | None:
    """The configured label of a bearer id, or None (unmapped, ambiguous, empty registry)."""
    return accounts.bearer_labels().get(bearer)


def registry_account(label_of: Callable[[str], str | None] = registry_label) -> AccountMapper:
    """Stable scope for a bearer id with exactly one configured label, else source_local."""

    def account(bearer: str) -> Mapping[str, str]:
        try:
            label = label_of(bearer)
        except Exception:  # an unreadable registry is unbound, never a page error
            log.exception("quota history account lookup failed")
            M_OBSERVATORY_PROVIDER_ERRORS.labels(provider="quota_account").inc()
            return source_local_account(bearer)
        if isinstance(label, str) and _ALIAS.fullmatch(label):
            return {"kind": "stable", "namespace": NAMESPACE, "account_key": label}
        return source_local_account(bearer)

    return account


@dataclasses.dataclass(frozen=True, slots=True)
class _Row:
    line: bytes
    sampled_at: float
    recorded_at: float
    bearer: str
    util: float
    reset: float
    event: object
    defect: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class _Withheld:
    status: str
    code: str


@dataclasses.dataclass(frozen=True, slots=True)
class _Admitted:
    bearer: str
    account: Mapping[str, str]
    history: QuotaHistoryResult
    freshness: FreshnessInput
    policy: ForecastPolicy
    newest_at: float


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _read_tail(path: Path, limit: int) -> tuple[list[bytes], bool]:
    """Complete lines of the last ``limit`` bytes and whether that reached the file start."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            take = min(size, limit)
            fh.seek(size - take)
            lines = fh.read(take).split(b"\n")
    except FileNotFoundError:
        return [], True
    return (lines if take == size else lines[1:]), take == size


def _parse(lines: list[bytes]) -> list[_Row]:
    """Rows carrying a 7d reading, oldest first. Torn or foreign lines are not rows."""
    rows: list[_Row] = []
    for line in lines:
        try:
            raw = json.loads(line)
        except ValueError:
            continue  # a torn first or last line, or a crash mid-write
        if not isinstance(raw, dict) or raw.get("util_7d") is None:
            continue
        defect = _row_defect(raw)
        if defect is not None:
            # Keep the position: a bad row still ends a clean run, with its own reason.
            rows.append(_Row(line, math.nan, math.nan, "", math.nan, math.nan, None, defect))
            continue
        rows.append(
            _Row(
                line,
                float(raw["sampled_at"]),
                float(raw["recorder_observed_at"]),
                raw["bearer"],
                float(raw["util_7d"]),
                float(raw["reset_7d"]),
                raw.get("event_7d"),
            )
        )
    return rows


def _row_defect(raw: Mapping[str, Any]) -> str | None:
    if raw.get("producer_revision") != meter_recorder.PRODUCER_REVISION:
        return "producer_revision"
    if raw.get("clock_authority") != meter_recorder.CLOCK_AUTHORITY:
        return "clock_authority"
    if raw.get("duplicate_sample") is not False:
        return "duplicate_sample"  # True is a repeat; unknown is not evidence of a fresh sample
    if raw.get("measured_or_projected") != "measured":
        return "sample_not_measured"
    util, reset = raw.get("util_7d"), raw.get("reset_7d")
    bearer = raw.get("bearer")
    if not (
        _number(util)
        and 0 <= util <= 1
        and _number(reset)
        and reset > 0
        and _number(raw.get("sampled_at"))
        and _number(raw.get("recorder_observed_at"))
        and raw["recorder_observed_at"] >= raw["sampled_at"] > 0
        and isinstance(bearer, str)
        and bearer
    ):
        return "invalid_meter_row"
    return None


def _load(path: Path) -> list[_Row]:
    lines, covered = _read_tail(path, READ_BYTES)
    rows = _parse(lines)
    seen = [row.sampled_at for row in rows if row.defect is None]
    if covered and (not seen or seen[-1] - seen[0] < LOOKBACK_S):
        older, _ = _read_tail(path.with_name(path.name + ".1"), READ_BYTES)
        rows = _parse(older) + rows
    return rows


def _end_reason(newer: _Row, older: _Row, bearer: str, reset: float) -> str | None:
    """Why ``older`` cannot join the run ending at ``newer``; None when it can."""
    if older.defect is not None:
        return older.defect
    if older.bearer != bearer:
        return "multiple_accounts"
    if older.reset != reset:
        return "window_reset"
    if older.sampled_at >= newer.sampled_at:
        return "non_monotone_time"
    if newer.sampled_at - older.sampled_at > MAX_GAP_S:
        return "observation_gap"
    if older.util > newer.util:
        return "recalibration" if newer.event == "recalibration" else "utilization_fell"
    return None


def _thin(run: list[_Row]) -> list[_Row]:
    """Real rows only: newest, then the last row of each strictly lower level before it."""
    kept = [run[-1]]
    for row in reversed(run[:-1]):
        if row.util < kept[-1].util:
            kept.append(row)
    kept.reverse()
    if len(kept) == 1 and len(run) >= 3:
        return [run[0], run[len(run) // 2], run[-1]]
    return kept


def _at(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


def _digest(*parts: bytes) -> str:
    return hashlib.new(_DIGEST, b"\n".join(parts)).hexdigest()


def _analyze(rows: list[_Row], account: AccountMapper) -> _Admitted | _Withheld:
    if not rows:
        return _Withheld("missing", "meter_history_absent")
    newest = rows[-1]
    if newest.defect is not None:
        return _Withheld("rejected", newest.defect)
    run = [newest]
    ended_by: str | None = None
    for older in reversed(rows[:-1]):
        ended_by = _end_reason(run[-1], older, newest.bearer, newest.reset)
        if ended_by is not None or newest.sampled_at - older.sampled_at > LOOKBACK_S:
            break
        run.append(older)
    run.reverse()
    kept = _thin(run)
    shortfall = None
    if len(kept) < 3:
        shortfall = "insufficient_observations"
    elif kept[-1].sampled_at - kept[0].sampled_at < MIN_SPAN_S:
        shortfall = "insufficient_fit_span"
    if shortfall is not None:
        return _Withheld("rejected" if ended_by in _REJECTED else "unknown", ended_by or shortfall)
    horizon = newest.reset - newest.sampled_at
    if horizon <= 0:
        return _Withheld("rejected", "reset_boundary")
    return _admit(run, kept, horizon, account(newest.bearer))


def attestation_fields(
    run: list[_Row], kept: list[_Row], account: Mapping[str, str]
) -> dict[str, Any]:
    """What the continuity proof digests: bounds, times and the account binding only."""
    return {
        "max_gap_s": MAX_GAP_S,
        "lookback_s": LOOKBACK_S,
        "bearer_sha256": _digest(kept[-1].bearer.encode()),
        "reset_7d": kept[-1].reset,
        "run": [run[0].sampled_at, run[-1].sampled_at, len(run)],
        "kept": [row.sampled_at for row in kept],
        "account": {
            key: account[key] for key in ("kind", "namespace", "account_key") if key in account
        },
    }


def _admit(
    run: list[_Row], kept: list[_Row], horizon: float, account: Mapping[str, str]
) -> _Admitted | _Withheld:
    newest = kept[-1]
    times = [_at(row.sampled_at) for row in kept]
    generation = Generation(
        "meter-recorder",
        meter_recorder.PRODUCER_REVISION,
        _digest(meter_recorder.PRODUCER_REVISION.encode()),
    )
    attestation = json.dumps(
        attestation_fields(run, kept, account), sort_keys=True, separators=(",", ":")
    )
    scope = (
        Scope(POPULATION, (("account", account["account_key"]),), account["namespace"])
        if account.get("kind") == "stable"
        else Scope(POPULATION)
    )
    evidence = Evidence(
        SourceRef("quota-meter-log", _digest(*(row.line for row in run)), generation),
        Window(times[0], times[-1] + timedelta(microseconds=1), half_open=True),
        scope,
        MEASURE,
        UNIT,
        Coverage(
            "complete",
            refs=(SourceRef("quota-meter-continuity", _digest(attestation.encode()), generation),),
        ),
    )
    reset = _at(newest.reset)
    samples = tuple(
        QuotaHistorySample(
            snapshot=QuotaSnapshot(
                constraint_kind="subscription-window",
                native_meter_key=METER_KEY,
                account_scope=cast(Any, dict(account)),
                unit=UNIT,
                remaining=None,
                used=round(row.util * 100, 6),
                limit=100,
                denominator=None,
                observed_at=at,
                observed_reset_at=reset,
            ),
            evidence=evidence,
        )
        for row, at in zip(kept, times, strict=True)
    )
    longest = max((b - a).total_seconds() for a, b in zip(times, times[1:], strict=False))
    return _Admitted(
        bearer=newest.bearer,
        account=dict(account),
        history={"status": "observed", "value": samples, "evidence": evidence, "reason": None},
        freshness={
            "observed_at": times[-1].timestamp(),
            "published_at": newest.recorded_at,
            "now": 0.0,
            "max_age_s": MAX_AGE_S,
            "generation": generation.id,
        },
        # Continuity is proven at full rate above, so the thinned steps (level
        # durations) are allowed to be longer than the full-rate gap bound.
        policy=ForecastPolicy(MIN_SPAN_S, max(MAX_GAP_S, longest), horizon),
        newest_at=newest.sampled_at,
    )


def _withheld_history(item: _Withheld) -> QuotaHistoryResult:
    state = item.status if item.status in {"missing", "rejected", "unknown"} else "unknown"
    evidence = Evidence(None, None, None, None, None, Coverage(state, (item.code,)))
    reason = {"code": item.code, "message": item.code.replace("_", " ")}
    return cast(
        QuotaHistoryResult,
        {"status": state, "value": None, "evidence": evidence, "reason": reason},
    )


class QuotaHistoryProvider:
    """Stat-keyed cache over the meter tail; the analysis is recomputed only on change."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        path: Path | None = None,
        account: AccountMapper | None = None,
    ) -> None:
        self._clock = clock
        self._path = path
        self._account = registry_account() if account is None else account
        # The overview worker and the Observatory can overlap. Publish one (key, value)
        # pair so a new stat key can never qualify an old analysis, or vice versa.
        self._cache: tuple[object, _Admitted | _Withheld | None] = (None, None)

    def _meter_path(self) -> Path | None:
        return self._path if self._path is not None else meter_recorder.default_path()

    def _stat_key(self, path: Path) -> tuple:
        key = []
        for source in (path, path.with_name(path.name + ".1")):
            try:
                st = source.stat()
            except FileNotFoundError:
                key.append(None)
            else:
                key.append((st.st_mtime_ns, st.st_size, st.st_ino))
        return (str(path), *key)

    def read(self) -> tuple[QuotaHistoryResult, FreshnessInput | None, ForecastPolicy | None]:
        path = self._meter_path()
        if path is None:
            return _withheld_history(_Withheld("missing", "meter_log_disabled")), None, None
        key = self._stat_key(path)
        cached_key, found = self._cache
        # The registry is read NOW: a rotated or removed credential drops the binding
        # even when the meter file has not changed.
        bound = isinstance(found, _Admitted) and dict(self._account(found.bearer)) == found.account
        if key != cached_key or found is None or not (bound or isinstance(found, _Withheld)):
            found = _analyze(_load(path), self._account)
            self._cache = key, found
        if isinstance(found, _Withheld):
            return _withheld_history(found), None, None
        now = self._clock()
        if now - found.newest_at >= MAX_AGE_S:
            return _withheld_history(_Withheld("unknown", "stale_history")), None, None
        return found.history, cast(FreshnessInput, {**found.freshness, "now": now}), found.policy


def make_quota_resolver(
    base: Callable[..., Any] | None, provider: QuotaHistoryProvider
) -> Callable[..., Any]:
    """Wrap ``base``; add only the three quota fields, and only if ``base`` left them unset."""
    from .routes import ObservatoryInputs, PlanAwareResolver, plan_source

    def resolve(
        source: Callable[..., Any] | None, selection: Mapping[str, Any] | None = None
    ) -> ObservatoryInputs:
        inputs = source(selection) if source is not None else ObservatoryInputs()
        try:
            history, freshness, policy = provider.read()
        except Exception:  # the page must never fail because of this provider
            log.exception("quota history provider failed")
            M_OBSERVATORY_PROVIDER_ERRORS.labels(provider="quota_history").inc()
            history = _withheld_history(_Withheld("rejected", "quota_provider_error"))
            freshness = policy = None
        return dataclasses.replace(
            inputs,
            quota_history=history if inputs.quota_history is None else inputs.quota_history,
            quota_freshness=freshness if inputs.quota_freshness is None else inputs.quota_freshness,
            forecast_policy=policy if inputs.forecast_policy is None else inputs.forecast_policy,
        )

    return PlanAwareResolver(partial(resolve, base), partial(resolve, plan_source(base)))


def attach_quota_history(
    app: Any,
    *,
    clock: Callable[[], float] = time.time,
    path: Path | None = None,
    account: AccountMapper | None = None,
) -> None:
    """Wrap the registered resolver. Call after ``attach_process_health`` and before ``attach_ui``.

    With ``THROTTLE_QUOTA_HISTORY`` off the resolver is left exactly as it was.
    """
    from .routes import OBSERVATORY_INPUTS

    if not enabled():
        return
    provider = QuotaHistoryProvider(clock=clock, path=path, account=account)
    app[OBSERVATORY_INPUTS] = make_quota_resolver(app.get(OBSERVATORY_INPUTS), provider)


__all__ = [
    "ENV",
    "QuotaHistoryProvider",
    "attach_quota_history",
    "enabled",
    "make_quota_resolver",
    "registry_account",
    "source_local_account",
]
