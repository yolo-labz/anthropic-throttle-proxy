"""Read only VDO's verified outcome aggregate, never its attempts or PRs."""

import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .observatory_interval_coverage import _json_object

ENV = "THROTTLE_VDO_SNAPSHOT_PATH"
MAX_BYTES = 1024 * 1024


def _refusal(overview: Mapping[str, Any], now: datetime) -> str | None:
    generation = overview["generation"]
    pointer = overview["pointer"]
    freshness = overview["freshness"]
    limit = freshness["max_age_minutes"]
    published = datetime.fromisoformat(overview["published_at"])
    if overview["view"] != "overview" or not isinstance(generation, str) or not generation:
        return "invalid overview"
    if not generation == pointer["generation"] == overview["published_generation"]:
        return "generation mismatch"
    if (
        overview["accepted"] is not True
        or pointer["accepted"] is not True
        or not overview["quality"] == pointer["quality"] == "passed"
    ):
        return "publication not accepted"
    if type(limit) is not int or limit <= 0 or published.tzinfo is None or now.tzinfo is None:
        return "invalid publication clock or freshness policy"
    if now < published:
        return "publication time is in the future"
    if overview["stale"] is not False or (now - published).total_seconds() > limit * 60:
        return "stale publication"
    if freshness["state"] != "fresh":
        return "freshness not confirmed"
    return None


def accepted_outcome_count(overview: Mapping[str, Any] | None, *, now: datetime) -> int | None:
    """Query an already admitted ds:vdo-witness-snapshot overview at the reader clock.

    VDO's outcome_funnel.build verifies the independent pass and keys by board
    objective before counting. No verified evidence means unavailable, not zero.
    Never infer attribution or a per-delivery ratio from the count.
    """
    if overview is None:
        return None
    try:
        if _refusal(overview, now) is not None:
            return None
        funnel = overview["outcome_funnel"]
        invariants = funnel["invariants"]
        chains = funnel["chains"]
        verified, served, rejected = chains["verified"], chains["served"], chains["rejected"]
        stage = funnel["board_stages"]["keyed_production_chain_with_independent_pass"]
        exact = funnel["levels"]["exact_keyed_production_chain"]
        if (
            funnel["schema"] == "vdo.outcome-funnel.v1"
            and funnel["state"] == "ok"
            and invariants["ids_unique"] is True
            and invariants["stages_monotone"] is True
            and invariants["levels_sum_to_registered"] is True
            and all(type(n) is int for n in (verified, stage, exact, served, rejected))
            and rejected == 0
            and 0 < verified <= served
            and verified == stage == exact
        ):
            return verified
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return None


@dataclass(frozen=True, slots=True)
class OutcomeReading:
    refusal: str | None
    count: int | None = None
    generation: str | None = None
    published_at: datetime | None = None
    observed_through: datetime | None = None
    age_s: int | None = None
    max_age_s: int | None = None


def _stamp(raw: str) -> datetime:
    stamp = datetime.fromisoformat(raw)
    if stamp.tzinfo is None or stamp.timestamp() < 0:
        raise ValueError("invalid publication time")
    return stamp.astimezone(UTC)


def _outcome_refusal(document: dict, now: datetime) -> str:
    if reason := _refusal(document, now):
        return reason
    try:
        rejected = document["outcome_funnel"]["chains"]["rejected"]
    except (KeyError, TypeError):
        return "unverified outcome evidence"
    if type(rejected) is int and rejected > 0:
        return "rejected chains"
    return "unverified outcome evidence"


def read_snapshot(*, now: datetime) -> OutcomeReading:
    """Worker-thread read of the operator's local, aggregate-only VDO publication."""
    path = os.environ.get(ENV, "").strip()
    if not path:
        return OutcomeReading("snapshot not configured")
    path = os.path.expanduser(path)
    if not os.path.isabs(path):
        return OutcomeReading("invalid snapshot path")
    try:
        # Check the open descriptor: current/ can be repointed at publication time.
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                return OutcomeReading("not a regular snapshot file")
            raw = source.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return OutcomeReading("snapshot exceeds size limit")
        document = _json_object(raw)
        generation = document["generation"]
        # VDO witness_v2.resolve pin syntax, capped before exposing it in the UI.
        if not re.fullmatch(r"lake-[0-9a-z]{1,59}", generation):
            return OutcomeReading("invalid generation")
        published = _stamp(document["published_at"])
        observed = document.get("observed_through")
        through = _stamp(observed) if observed is not None else None
        if now.tzinfo is None:
            return OutcomeReading("invalid publication clock or freshness policy")
        age = (now - published).total_seconds()
        limit = document["freshness"]["max_age_minutes"]
        count = accepted_outcome_count(document, now=now)
        refusal = None
        if count is None:
            refusal = _outcome_refusal(document, now)
        elif through is None:
            count, refusal = None, "observation time unavailable"
        elif through > published:
            count, refusal = None, "observation follows publication"
        return OutcomeReading(
            refusal,
            count,
            generation,
            published,
            through,
            int(age) if age >= 0 else None,
            limit * 60 if type(limit) is int and limit > 0 else None,
        )
    except OSError:
        return OutcomeReading("snapshot missing or unreadable")
    except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
        return OutcomeReading("invalid snapshot")
