"""Synthetic ``meter_recorder.v2`` rows for the quota-history producer tests."""

import json
from pathlib import Path

from anthropic_throttle_proxy import meter_recorder

T0 = 1_797_000_000.0
RESET = T0 + 5 * 86400


def row(t, util, *, bearer="b1", reset=RESET, **changes):
    return {
        "epoch": int(t) + 3,
        "bearer": bearer,
        "sampled_at": t,
        "sample_age_s": 3.0,
        "recorder_observed_at": t + 3,
        "proxy_header_observed_at": t,
        "clock_authority": meter_recorder.CLOCK_AUTHORITY,
        "clock_uncertainty": None,
        "producer_revision": meter_recorder.PRODUCER_REVISION,
        "duplicate_sample": False,
        "measured_or_projected": "measured",
        "util_5h": None,
        "util_7d": util,
        "reset_7d": reset,
        "status_7d": "allowed",
        "event_7d": "steady",
    } | changes


def rising(minutes, *, start=0, level_minutes=2, base=0.30, **changes):
    """One row a minute; utilization rises 0.01 every ``level_minutes`` minutes."""
    return [
        row(T0 + 60 * i, round(base + 0.01 * (i // level_minutes), 2), **changes)
        for i in range(start, start + minutes)
    ]


def write(path: Path, rows, *, tail=b""):
    path.write_bytes(
        b"".join(json.dumps(r, separators=(",", ":")).encode() + b"\n" for r in rows) + tail
    )


def now_after(rows):
    return rows[-1]["sampled_at"] + 10.0
