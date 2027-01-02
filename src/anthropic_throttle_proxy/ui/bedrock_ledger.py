"""Amazon Bedrock FinOps panel: read-only projection of ``metered-spend.v2``.

Pi Bedrock seats call Converse directly (``pi-bedrock-default.ts`` +
``pi-bedrock-cost.ts``) and append per-turn ledger rows to
``metered-spend-v2.jsonl`` — they do NOT pass through this proxy's HTTP handler.

Configuration and visibility (explicit):
* Ledger path precedence: ``THROTTLE_BEDROCK_SPEND_FILE`` (panel-specific override),
  then ``THROTTLE_METERED_SPEND_V2_FILE`` (same env ``pi-bedrock-cost.ts`` writes to),
  then ``<THROTTLE_LANES_STATE_DIR>/metered-spend-v2.jsonl``, then the default
  ``~/.local/state/throttle-lanes/metered-spend-v2.jsonl``.
* ``THROTTLE_BEDROCK_SPEND_FILE`` set → enabled even if the file is missing so a
  broken operator override surfaces in the panel; any writer-path override or
  existing default file enables it; otherwise ``panel_enabled()`` is False.
* Policy path: ``THROTTLE_METERED_POLICY_FILE``, then sibling ``metered-policy.json``
  beside the resolved ledger file (same as ``pi-bedrock-default.ts``).

File I/O happens ONLY in UI routes via ``asyncio.to_thread``:
* First read seeks to the trailing ``MAX_TAIL_BYTES`` (16 MiB) and skips the
  partial first line (a seek artifact, never counted as malformed). A torn
  trailing line without ``\\n`` is held back by keeping the cursor at the last
  complete newline, so the next poll completes it instead of losing it.
* Subsequent polls on the same ``(st_dev, st_ino)`` seek to the last consumed
  newline and read ONLY appended bytes; rotation/shrink/large delta falls back
  to the bounded 16 MiB tail seek.
* Entries are folded into an hourly index (25h retention, one row per model+tier
  per hour), so projection cost depends on hours × models, never on 50k+ rows.
* Exact ``(st_dev, st_ino, st_mtime_ns, st_size)`` repeats skip re-reading and
  re-aggregating and only refresh the freshness label against ``now``.
* ``/__throttle/health`` and ``/metrics`` never touch this module. Malformed
  lines are counted, never raised; errors show only exception class + basename.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Final

logger = logging.getLogger(__name__)

ENV: Final[str] = "THROTTLE_BEDROCK_SPEND_FILE"
WRITER_ENV: Final[str] = "THROTTLE_METERED_SPEND_V2_FILE"
LANES_DIR_ENV: Final[str] = "THROTTLE_LANES_STATE_DIR"
POLICY_ENV: Final[str] = "THROTTLE_METERED_POLICY_FILE"
DEFAULT_DIR: Final[Path] = Path.home() / ".local" / "state" / "throttle-lanes"
DEFAULT_PATH: Final[Path] = DEFAULT_DIR / "metered-spend-v2.jsonl"
SCHEMA: Final[str] = "metered-spend.v2"
PROVIDER: Final[str] = "amazon-bedrock"
MAX_TAIL_BYTES: Final[int] = 16 * 1024 * 1024
MAX_PARTIAL_BYTES: Final[int] = 1024 * 1024
MAX_POLICY_BYTES: Final[int] = 256 * 1024
MAX_MODEL_ROWS: Final[int] = 50

WINDOW_1H_S: Final[int] = 3600
WINDOW_6H_S: Final[int] = 6 * 3600
WINDOW_24H_S: Final[int] = 24 * 3600
RETENTION_HOURS: Final[int] = 26
SPARKLINE_HOURS: Final[int] = 12
CLOCK_SKEW_S: Final[int] = 60

FRESH_WARN_S: Final[int] = 10 * 60
FRESH_STALE_S: Final[int] = 60 * 60

# Official published AWS Standard CRIS rates (USD per 1M tokens) from pi-bedrock-cost.ts.
# Flex is 0.5x Standard across all classes. Unknown models: ledger USD only, never guessed.
STANDARD_RATES_PER_MTOK: Final[dict[str, dict[str, float]]] = {
    "global.moonshotai.kimi-k3.2-flash": {
        "input": 0.36,
        "output": 1.44,
        "cacheRead": 0.0072,
        "cacheWrite": 0.54,
    },
    "us.moonshotai.kimi-k3.2-flash": {
        "input": 0.396,
        "output": 1.584,
        "cacheRead": 0.00792,
        "cacheWrite": 0.594,
    },
}
# [requests, cost_usd, input, cacheWrite, cacheRead, output]
_MET_IDX = 2

CAP_KEYS: Final[tuple[str, ...]] = (
    "max_usd",
    "spend_cap_usd",
    "cap_usd",
    "budget_usd",
    "monthly_cap_usd",
    "daily_cap_usd",
    "max_spend_usd",
    "spend_limit_usd",
)

_BRT = timezone(timedelta(hours=-3))
_CLASSES = ("input", "cacheWrite", "cacheRead", "output")
_CLASS_LABELS = (
    ("input", "fresh input"),
    ("cacheWrite", "cache write"),
    ("cacheRead", "cache read"),
    ("output", "output"),
)
_BAR_CLASS = {
    "input": "fresh_input",
    "cacheWrite": "cache_write",
    "cacheRead": "cache_read",
    "output": "output",
}
_TIER_ALIASES = {
    "default": "default",
    "standard": "default",
    "off": "default",
    "none": "default",
    "flex": "flex",
    "priority": "priority",
}


def _new_cell() -> list[Any]:
    # [requests, cost_usd, input, cacheWrite, cacheRead, output]
    return [0, 0.0, 0, 0, 0, 0]


class _MinuteBucket:
    __slots__ = ("lo_ts", "hi_ts", "cells", "entries")

    def __init__(self) -> None:
        self.lo_ts = float("inf")
        self.hi_ts = 0.0
        self.cells: dict[tuple[str, str], list[Any]] = {}
        self.entries: list[tuple[Any, ...]] = []

    def clone(self) -> _MinuteBucket:
        b = _MinuteBucket()
        b.lo_ts = self.lo_ts
        b.hi_ts = self.hi_ts
        b.cells = {k: list(v) for k, v in self.cells.items()}
        b.entries = list(self.entries)
        return b


class _Index:
    """Minute-bucket index + append cursor. Updated atomically per poll."""

    def __init__(self) -> None:
        self.identity: tuple[int, int] | None = None
        self.file_key: tuple[str, int, int, int, int] | None = None
        self.next_offset = 0
        # Last <=512 bytes before next_offset: guards same-inode overwrite/copytruncate.
        self.anchor = b""
        # minute_epoch -> _MinuteBucket (26h retention)
        self.buckets: dict[int, _MinuteBucket] = {}
        self.meta: dict[str, Any] = {}


_index = _Index()
_policy_cache: dict[str, Any] = {"key": None, "result": None}


def spend_path() -> tuple[Path, str]:
    """Return (ledger path, source label) matching pi-bedrock-cost.ts resolution."""
    panel_raw = os.environ.get(ENV, "").strip()
    if panel_raw:
        return Path(panel_raw), ENV
    writer_raw = os.environ.get(WRITER_ENV, "").strip()
    if writer_raw:
        return Path(writer_raw), WRITER_ENV
    lanes_dir = os.environ.get(LANES_DIR_ENV, "").strip()
    if lanes_dir:
        return Path(lanes_dir) / "metered-spend-v2.jsonl", f"{LANES_DIR_ENV}/metered-spend-v2.jsonl"
    return DEFAULT_PATH, "default"


def panel_enabled() -> bool:
    """True iff panel env is set, a writer path override is set, or default file exists."""
    if os.environ.get(ENV, "").strip() or os.environ.get(WRITER_ENV, "").strip():
        return True
    path, _ = spend_path()
    try:
        return path.is_file()
    except OSError:
        return False


def policy_path_for(spend_file: Path) -> Path:
    override = os.environ.get(POLICY_ENV, "").strip()
    return Path(override) if override else spend_file.parent / "metered-policy.json"


def _stat_key(path: Path) -> tuple[str, int, int, int, int]:
    st = path.stat()
    return str(path), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size


def _nonneg_int(value: Any) -> int:
    if type(value) is int and 0 <= value < 1_000_000_000_000_000:
        return value
    if type(value) is float and math.isfinite(value) and 0 <= value < 1_000_000_000_000_000:
        return int(value)
    return 0


def _fold_entry(buckets: dict[int, _MinuteBucket], row: Mapping[str, Any]) -> bool:
    """Fold one decoded row into the minute index. Returns False for non-Bedrock."""
    if not isinstance(row, dict) or row.get("provider") != PROVIDER:
        return False
    schema = row.get("schema")
    if schema is not None and schema != SCHEMA:
        return False
    ts = row.get("timestamp")
    cost = row.get("cost_usd")
    model = row.get("model")
    if (
        type(ts) not in (int, float)
        or not math.isfinite(ts)
        or ts < 0
        or type(cost) not in (int, float)
        or not math.isfinite(cost)
        or cost < 0
        or not isinstance(model, str)
        or not model.strip()
    ):
        raise ValueError("invalid bedrock row")
    clean_model = model.strip()[:120]
    if not clean_model.isprintable() or not clean_model:
        clean_model = "unknown-model"
    tier = _TIER_ALIASES.get(str(row.get("service_tier") or "flex").strip().lower(), "flex")
    usage = row.get("usage")
    if isinstance(usage, Mapping):
        ci = _nonneg_int(usage.get("input"))
        cw = _nonneg_int(usage.get("cacheWrite"))
        cr = _nonneg_int(usage.get("cacheRead"))
        co = _nonneg_int(usage.get("output"))
    else:
        ci = cw = cr = co = 0

    minute = int(ts // 60)
    bucket = buckets.get(minute)
    if bucket is None:
        bucket = _MinuteBucket()
        buckets[minute] = bucket
    fts = float(ts)
    bucket.lo_ts = min(bucket.lo_ts, fts)
    bucket.hi_ts = max(bucket.hi_ts, fts)
    bucket.entries.append((fts, clean_model, tier, float(cost), ci, cw, cr, co))
    key = (clean_model, tier)
    cell = bucket.cells.get(key)
    if cell is None:
        cell = [0, 0.0, 0, 0, 0, 0]
        bucket.cells[key] = cell
    cell[0] += 1
    cell[1] += float(cost)
    cell[2] += ci
    cell[3] += cw
    cell[4] += cr
    cell[5] += co
    return True


def _parse_chunk(
    chunk: bytes, *, start_offset: int, end_offset: int, buckets: dict[int, _MinuteBucket]
) -> tuple[int, int, int, int]:
    """Fold complete newline-terminated lines of ``chunk`` into ``buckets``.

    Returns ``(malformed, skipped_other, torn_unfinished, next_offset)``.
    ``next_offset`` is the first unconsumed byte (start of any unterminated partial
    line), so the next delta poll re-reads the partial prefix and completes it.
    """
    nl_last = chunk.rfind(b"\n")
    if nl_last == -1:
        too_long = (end_offset - start_offset) > MAX_PARTIAL_BYTES
        malformed = 1 if (too_long and chunk.strip()) else 0
        next_offset = end_offset if too_long else start_offset
        torn = 0 if too_long else (1 if chunk.strip() else 0)
        return malformed, 0, torn, next_offset

    leftover = chunk[nl_last + 1 :]
    next_offset = start_offset + nl_last + 1
    malformed = 0
    skipped_other = 0
    if len(leftover) > MAX_PARTIAL_BYTES:
        malformed += 1
        next_offset = end_offset
        leftover = b""

    for raw in chunk[: nl_last + 1].split(b"\n"):
        if not raw.strip():
            continue
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            malformed += 1
            continue
        if not isinstance(decoded, dict) or decoded.get("provider") != PROVIDER:
            skipped_other += 1
            continue
        try:
            if not _fold_entry(buckets, decoded):
                skipped_other += 1
        except ValueError:
            malformed += 1
    torn = 1 if leftover.strip() else 0
    return malformed, skipped_other, torn, next_offset


def _prune_buckets(buckets: dict[int, _MinuteBucket], now: float) -> None:
    oldest_minute = int((now - (RETENTION_HOURS * 3600)) // 60)
    for minute in [m for m in buckets if m < oldest_minute]:
        del buckets[minute]


def _parse_tail_into_fresh(path: Path, key: tuple[str, int, int, int, int], now: float) -> None:
    """Cold / rotation read: seek to last 16 MiB, skip partial first line."""
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        end = fh.tell()
        offset = max(0, end - MAX_TAIL_BYTES)
        prefix_byte = b""
        if offset > 0:
            fh.seek(offset - 1)
            prefix_byte = fh.read(1)
        fh.seek(offset)
        chunk = fh.read(MAX_TAIL_BYTES)

    body_offset = offset
    remainder = chunk
    if offset > 0 and prefix_byte != b"\n":
        nl = chunk.find(b"\n")
        if nl == -1:
            remainder = b""
            body_offset = end
        else:
            remainder = chunk[nl + 1 :]
            body_offset = offset + nl + 1

    buckets: dict[int, _MinuteBucket] = {}
    malformed, skipped, torn, next_off = _parse_chunk(
        remainder, start_offset=body_offset, end_offset=end, buckets=buckets
    )
    _prune_buckets(buckets, now)
    _index.identity = (key[1], key[2])
    _index.next_offset = next_off
    rel_end = max(0, next_off - body_offset)
    _index.anchor = remainder[max(0, rel_end - 512) : rel_end]
    _index.buckets = buckets
    _index.meta = {
        "malformed_lines": malformed,
        "non_bedrock_lines": skipped,
        "torn_lines": torn,
        "window_truncated": offset > 0,
        "bytes_read_last_poll": len(chunk),
    }


def _extend_delta(path: Path, key: tuple[str, int, int, int, int], now: float) -> bool:
    """Append-only delta read from ``_index.next_offset`` on the same inode.

    Returns False when the anchor before the cursor no longer matches (in-place
    rewrite/copytruncate), so caller falls back to a fresh bounded tail seek.
    """
    anchor = _index.anchor
    start = max(0, _index.next_offset - len(anchor))
    with path.open("rb") as fh:
        fh.seek(start)
        raw = fh.read(len(anchor) + MAX_TAIL_BYTES)
    if raw[: len(anchor)] != anchor:
        return False
    new_data = raw[len(anchor) :]
    read_end = min(key[4], start + len(new_data))
    buckets = {m: b.clone() for m, b in _index.buckets.items()}
    malformed, skipped, torn, next_off = _parse_chunk(
        new_data, start_offset=start, end_offset=read_end, buckets=buckets
    )
    _prune_buckets(buckets, now)
    meta = dict(_index.meta)
    meta["malformed_lines"] += malformed
    meta["non_bedrock_lines"] += skipped
    meta["torn_lines"] = torn
    meta["bytes_read_last_poll"] = len(new_data)
    _index.next_offset = next_off
    rel = max(0, next_off - start)
    raw_prefix = raw[: len(anchor)] + new_data
    _index.anchor = raw_prefix[max(0, rel - 512) : rel]
    _index.buckets = buckets
    _index.meta = meta
    return True


def _read_tail(path: Path, now: float) -> dict[str, Any]:
    """Stat-keyed entry point; returns state + file_key or an error dict."""
    try:
        key = _stat_key(path)
    except OSError as exc:
        return {"state": "error", "error": f"ledger unreadable ({exc.__class__.__name__})"}

    identity = (key[1], key[2])
    cached = _index.file_key == key
    if not cached:
        try:
            extended = False
            if _index.identity == identity and key[4] >= _index.next_offset:
                extended = _extend_delta(path, key, now)
            if not extended:
                _parse_tail_into_fresh(path, key, now)
            _index.file_key = key if _stat_key(path) == key else None
        except OSError as exc:
            return {"state": "error", "error": f"ledger read failed ({exc.__class__.__name__})"}

    return {"state": "ok", "file_key": key, "cache_hit": cached}


def _new_window() -> dict[str, Any]:
    return {"requests": 0, "cost": 0.0, "counts": [0, 0, 0, 0]}


def _add_window(
    win: dict[str, Any], req: int, cost: float, ci: int, cw: int, cr: int, co: int
) -> None:
    win["requests"] += req
    win["cost"] += cost
    c = win["counts"]
    c[0] += ci
    c[1] += cw
    c[2] += cr
    c[3] += co


def _format_window(win: dict[str, Any], hours: int) -> dict[str, Any]:
    counts = win["counts"]
    cost = win["cost"]
    total_tokens = sum(counts)
    burn = cost / hours
    return {
        "hours": hours,
        "requests": win["requests"],
        "cost_usd": round(cost, 6),
        "cost_label": _usd(cost),
        "burn_per_h_usd": round(burn, 6),
        "burn_label": f"{_usd(burn)}/h",
        "counts": dict(zip(_CLASSES, counts, strict=True)),
        "total_tokens": total_tokens,
        "classes": [
            {
                "key": k,
                "label": label,
                "tokens": counts[i],
                "tokens_label": compact(counts[i]),
                "share_pct": round(100.0 * counts[i] / total_tokens, 1) if total_tokens else 0.0,
                "bar_class": _BAR_CLASS[k],
            }
            for i, (k, label) in enumerate(_CLASS_LABELS)
        ],
    }


def _accumulate_models(
    model_acc: dict[str, dict[str, Any]],
    model: str,
    tier: str,
    cell: tuple[int, float, int, int, int, int] | list[Any],
) -> None:
    ma = model_acc.get(model)
    if ma is None:
        ma = model_acc[model] = {
            "model": model,
            "requests": 0,
            "cost": 0.0,
            "counts": [0, 0, 0, 0],
            "tiers": set(),
        }
    ma["requests"] += cell[0]
    ma["cost"] += cell[1]
    for i in range(4):
        ma["counts"][i] += cell[2 + i]
    ma["tiers"].add(tier)


def _accumulate_tier(tier_counts: dict[str, list[Any]], tier: str, reqs: int, cost: float) -> None:
    tc = tier_counts.get(tier)
    if tc is None:
        tc = tier_counts[tier] = [0, 0.0]
    tc[0] += reqs
    tc[1] += cost


def _accumulate_flex(
    model: str,
    tier: str,
    cost: float,
    counts: Any,
    rows: int,
    flex_agg: list[Any],
) -> None:
    """Approximate Flex savings ONLY from published Standard rates (never ledger total)."""
    if tier != "flex":
        return
    rates = STANDARD_RATES_PER_MTOK.get(model)
    if rates is None:
        flex_agg[3] += rows
        return
    flex_agg[0] += cost
    flex_agg[2] += rows
    flex_agg[1] += (
        counts[0] * rates["input"]
        + counts[1] * rates["cacheWrite"]
        + counts[2] * rates["cacheRead"]
        + counts[3] * rates["output"]
    ) / 1_000_000.0


@dataclass
class _WindowSet:
    w1: dict[str, Any] = field(default_factory=lambda: _new_window())
    w6: dict[str, Any] = field(default_factory=lambda: _new_window())
    w24: dict[str, Any] = field(default_factory=lambda: _new_window())
    models: dict[str, dict[str, Any]] = field(default_factory=dict)
    tiers: dict[str, list[Any]] = field(default_factory=dict)
    flex: list[Any] = field(default_factory=lambda: [0.0, 0.0, 0, 0])
    last_ts: float | None = None


def _accumulate_one(
    acc: _WindowSet, ts: float, e: tuple, lo1: float, lo6: float, now: float
) -> None:
    cost, ci, cw, cr, co = e[3], e[4], e[5], e[6], e[7]
    _add_window(acc.w24, 1, cost, ci, cw, cr, co)
    if ts > lo6:
        _add_window(acc.w6, 1, cost, ci, cw, cr, co)
        if ts > lo1 and ts <= now:
            _add_window(acc.w1, 1, cost, ci, cw, cr, co)
    _accumulate_models(acc.models, e[1], e[2], (1, cost, ci, cw, cr, co))
    _accumulate_tier(acc.tiers, e[2], 1, cost)
    _accumulate_flex(e[1], e[2], cost, (ci, cw, cr, co), 1, acc.flex)


def _accumulate_full_minute(
    acc: _WindowSet, mb: _MinuteBucket, lo1: float, lo6: float, now: float
) -> None:
    fully_6 = mb.lo_ts > lo6 and mb.hi_ts <= now
    fully_1 = fully_6 and mb.lo_ts > lo1 and mb.hi_ts <= now
    for (model, tier), cell in mb.cells.items():
        _add_window(acc.w24, cell[0], cell[1], cell[2], cell[3], cell[4], cell[5])
        if fully_6:
            _add_window(acc.w6, cell[0], cell[1], cell[2], cell[3], cell[4], cell[5])
        if fully_1:
            _add_window(acc.w1, cell[0], cell[1], cell[2], cell[3], cell[4], cell[5])
        _accumulate_models(acc.models, model, tier, cell)
        _accumulate_tier(acc.tiers, tier, cell[0], cell[1])
        _accumulate_flex(model, tier, cell[1], cell[2:6], cell[0], acc.flex)
    if not (fully_6 and fully_1):
        for e in mb.entries:
            ts = e[0]
            if ts <= lo6 or ts > now:
                continue
            if not fully_6:
                _add_window(acc.w6, 1, e[3], e[4], e[5], e[6], e[7])
            if ts > lo1 and not fully_1:
                _add_window(acc.w1, 1, e[3], e[4], e[5], e[6], e[7])
    acc.last_ts = max(acc.last_ts or mb.hi_ts, mb.hi_ts)


def _accumulate_boundary_minute(
    acc: _WindowSet, mb: _MinuteBucket, lo24: float, lo1: float, lo6: float, now: float, hi: float
) -> None:
    for e in mb.entries:
        ts = e[0]
        if ts <= lo24 or ts > hi:
            continue
        if acc.last_ts is None or ts > acc.last_ts:
            acc.last_ts = ts
        _accumulate_one(acc, ts, e, lo1, lo6, now)


def _model_rows(model_acc: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(model_acc.values(), key=lambda m: (-m["cost"], m["model"]))[:MAX_MODEL_ROWS]
    rows = []
    for m in ordered:
        counts = dict(zip(_CLASSES, m["counts"], strict=True))
        rows.append(
            {
                "model": m["model"],
                "requests": m["requests"],
                "cost_usd": round(m["cost"], 6),
                "cost_label": _usd(m["cost"]),
                "counts": counts,
                "count_labels": {k: compact(v) for k, v in counts.items()},
                "tiers": ", ".join(sorted(m["tiers"])),
                "rates_known": m["model"] in STANDARD_RATES_PER_MTOK,
            }
        )
    return rows


def _hourly_bars(entries_iter, now: float) -> list[dict[str, Any]]:
    cur_hour = int(now // 3600)
    hour_base = (cur_hour - (SPARKLINE_HOURS - 1)) * 3600
    buckets = [
        {"hour_start": hour_base + i * 3600, "cost_usd": 0.0, "requests": 0}
        for i in range(SPARKLINE_HOURS)
    ]
    for ts, cost in entries_iter:
        if hour_base <= ts <= now:
            idx = int(ts // 3600) - cur_hour + (SPARKLINE_HOURS - 1)
            if 0 <= idx < SPARKLINE_HOURS:
                buckets[idx]["cost_usd"] += cost
                buckets[idx]["requests"] += 1
    max_cost = max((b["cost_usd"] for b in buckets), default=0.0)
    for b in buckets:
        b["pct"] = round(100.0 * b["cost_usd"] / max_cost, 1) if max_cost > 0 else 0.0
        b["cost_usd"] = round(b["cost_usd"], 6)
        b["label"] = datetime.fromtimestamp(b["hour_start"], _BRT).strftime("%H:%M")
        b["cost_label"] = _usd(b["cost_usd"])
        b["tip"] = f"{b['label']} BRT · {b['cost_label']} · {b['requests']} requests"
    return buckets


def _freshness(last_ts: float | None, now: float) -> tuple[str, float | None, str]:
    if last_ts is None:
        return "warn", None, "no Bedrock turns in 24h window"
    age_s = max(0.0, now - last_ts)
    level = "ok" if age_s < FRESH_WARN_S else ("warn" if age_s < FRESH_STALE_S else "crit")
    word = "live" if level == "ok" else ("ageing" if level == "warn" else "stale")
    return level, round(age_s, 1), f"{word} · last turn {_ago(age_s)} ago"


def _project(now: float, meta: dict[str, Any], *, cache_hit: bool) -> dict[str, Any]:
    """Project minute buckets into exact (now-W, now] windows and 24h breakdowns.

    Fully contained minute buckets sum pre-folded cells; only buckets straddling a
    boundary timestamp are filtered per entry.
    """
    hi = now + CLOCK_SKEW_S
    lo24, lo6, lo1 = now - WINDOW_24H_S, now - WINDOW_6H_S, now - WINDOW_1H_S
    acc = _WindowSet()
    for minute, mb in _index.buckets.items():
        if mb.hi_ts <= lo24 or minute < int(lo24 // 60) - 1:
            continue
        if mb.lo_ts > lo24 and mb.hi_ts <= hi:
            _accumulate_full_minute(acc, mb, lo1, lo6, now)
        else:
            _accumulate_boundary_minute(acc, mb, lo24, lo1, lo6, now, hi)

    spark = (
        (e[0], e[3])
        for mb in _index.buckets.values()
        if mb.hi_ts >= now - SPARKLINE_HOURS * 3600
        for e in mb.entries
    )
    flex_usd, std_usd, flex_n, unpriced = acc.flex
    savings = max(0.0, std_usd - flex_usd)
    level, age_s, fresh_label = _freshness(acc.last_ts, now)
    note = (
        f"approx: Std {_usd(std_usd)} vs Flex {_usd(flex_usd)} on {flex_n} known-rate rows"
        if flex_n
        else "no Flex rows with published Standard rates in 24h"
    )
    return {
        "schema": "bedrock-spend.v1",
        "state": "ok",
        "w1h": _format_window(acc.w1, 1),
        "w6h": _format_window(acc.w6, 6),
        "w24h": _format_window(acc.w24, 24),
        "tiers_24h": [
            {"tier": t, "requests": acc.tiers[t][0], "cost_usd": round(acc.tiers[t][1], 6)}
            for t in sorted(acc.tiers)
        ],
        "flex_savings_24h_usd": round(savings, 6),
        "flex_savings_label": _usd(savings),
        "flex_ledger_usd_priced_24h": round(flex_usd, 6),
        "flex_standard_equiv_usd_24h": round(std_usd, 6),
        "flex_savings_note": note,
        "unpriced_rows_24h": unpriced,
        "models_24h": _model_rows(acc.models),
        "hourly_12h": _hourly_bars(spark, now),
        "last_ts": acc.last_ts,
        "last_entry_brt": (
            datetime.fromtimestamp(acc.last_ts, UTC).astimezone(_BRT).strftime("%d/%m/%Y %H:%M:%S")
            if acc.last_ts is not None
            else None
        ),
        "age_s": age_s,
        "fresh_level": level,
        "fresh_label": fresh_label,
        "torn_lines": meta["torn_lines"],
        "malformed_lines": meta["malformed_lines"],
        "non_bedrock_lines": meta["non_bedrock_lines"],
        "window_truncated": meta["window_truncated"],
        "cache_hit": cache_hit,
    }


def _read_policy(path: Path) -> dict[str, Any]:
    try:
        key = _stat_key(path)
    except OSError as exc:
        return _policy_fallback(
            "missing", "policy unreadable · tier from ledger", exc.__class__.__name__
        )
    if _policy_cache.get("key") == key and isinstance(_policy_cache.get("result"), dict):
        return dict(_policy_cache["result"])
    try:
        if key[4] > MAX_POLICY_BYTES:
            raise ValueError("too large")
        doc = json.loads(path.read_text(encoding="utf-8"))
        prov = (doc.get("providers") or {}).get(PROVIDER) if isinstance(doc, dict) else None
        if not isinstance(prov, Mapping):
            out = _policy_fallback("absent", "no amazon-bedrock policy entry", "")
        else:
            out = _policy_from_provider(prov)
    except (OSError, ValueError, UnicodeDecodeError):
        out = _policy_fallback("invalid", "policy invalid · tier from ledger", "")
    if _safe_stat_key(path) == key:
        _policy_cache.update(key=key, result=out)
    return dict(out)


def _policy_from_provider(prov: Mapping[str, Any]) -> dict[str, Any]:
    enabled = prov.get("enabled") if isinstance(prov.get("enabled"), bool) else None
    caps: list[str] = []
    for ck in CAP_KEYS:
        v = prov.get(ck)
        if type(v) in (int, float) and math.isfinite(v) and v >= 0:
            caps.append(f"{ck}={v:g}")
    for nk_name in ("caps", "limits", "budget"):
        nested = prov.get(nk_name)
        if isinstance(nested, Mapping):
            for nk, nv in sorted(nested.items()):
                if type(nv) in (int, float) and math.isfinite(nv) and nv >= 0:
                    caps.append(f"{nk_name}.{nk}={nv:g}")
    tier_hint = "Flex" if enabled is not False else "disabled"
    if caps:
        badge = f"caps present ({tier_hint})"
        cap_detail = ", ".join(caps[:4])
    elif enabled is False:
        badge = "policy disabled"
        cap_detail = ""
    else:
        badge = "caps removed · Flex"
        cap_detail = ""
    models = prov.get("models") if isinstance(prov.get("models"), list) else []
    return {
        "state": "ok",
        "badge": badge,
        "caps_present": bool(caps),
        "cap_detail": cap_detail,
        "enabled": enabled,
        "models_count": len(models),
        "require_explicit_model": (
            prov.get("require_explicit_model_selection")
            if isinstance(prov.get("require_explicit_model_selection"), bool)
            else None
        ),
    }


def _policy_fallback(state: str, badge: str, detail: str) -> dict[str, Any]:
    return {
        "state": state,
        "badge": badge,
        "caps_present": False,
        "cap_detail": detail,
        "enabled": None,
        "models_count": 0,
        "require_explicit_model": None,
    }


def _safe_stat_key(path: Path) -> tuple[str, int, int, int, int] | None:
    try:
        return _stat_key(path)
    except OSError as exc:
        logger.debug("metered policy restat skipped (%s)", exc.__class__.__name__)
        return None


def view(now: float | None = None) -> dict[str, Any]:
    """Worker-thread entry point: tail read + hourly projection."""
    now = time.time() if now is None else now
    if not panel_enabled():
        return {"schema": "bedrock-spend.v1", "state": "disabled"}
    path, source_kind = spend_path()
    policy = _read_policy(policy_path_for(path))
    source_label = source_kind
    try:
        ledger = _read_tail(path, now)
    except Exception as exc:  # UI card must never 500 on odd file contents.
        return {
            "schema": "bedrock-spend.v1",
            "state": "error",
            "error": f"ledger parse error ({exc.__class__.__name__})",
            "file_name": "metered-spend-v2.jsonl",
            "source": source_label,
            "policy": policy,
        }
    if ledger.get("state") == "error":
        return {
            "schema": "bedrock-spend.v1",
            "state": "error",
            "error": ledger["error"],
            "file_name": "metered-spend-v2.jsonl",
            "source": source_label,
            "policy": policy,
        }
    doc = _project(now, _index.meta, cache_hit=bool(ledger.get("cache_hit")))
    return {**doc, "file_name": "metered-spend-v2.jsonl", "source": source_label, "policy": policy}


def _ago(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m" if s % 60 == 0 else f"{s // 60}m{s % 60:02d}s"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d"


def _usd(value: float) -> str:
    if value >= 100:
        return f"${value:,.2f}"
    if value >= 1:
        return f"${value:,.3f}"
    return f"${value:.4f}"


def compact(n: int | None) -> str:
    if n is None:
        return "unknown"
    for div, suffix in ((1_000_000_000, "G"), (1_000_000, "M"), (1_000, "k")):
        if n >= div:
            return f"{n / div:.1f}{suffix}"
    return str(n)
