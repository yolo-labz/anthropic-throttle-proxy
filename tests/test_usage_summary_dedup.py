"""usage_summary_from_sessions fork dedup on synthetic transcripts."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
from pathlib import Path

_PATH = (
    Path(__file__).resolve().parents[1]
    / "scripts/token-usage-lake/export/usage_summary_from_sessions.py"
)
_spec = importlib.util.spec_from_file_location("usfs_dedup", _PATH)
usfs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(usfs)

NOW = dt.datetime(2026, 11, 9, 12, 0, tzinfo=dt.UTC)
TS = "2026-11-09T11:00:00.000Z"
MSG = {"provider": "p", "model": "m"}
USAGE = ("fresh_input", "output", "cache_read", "cache_write", "reasoning")


def _write(path: Path, *entries: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")


def _session(sid: str, parent: Path | None = None) -> dict[str, object]:
    entry: dict[str, object] = {"type": "session", "id": sid, "timestamp": TS}
    if parent is not None:
        entry["parentSession"] = str(parent)
    return entry


def _call(entry_id: str | None, scale: int) -> dict[str, object]:
    usage = {
        "input": scale,
        "output": scale * 10,
        "cacheRead": scale * 100,
        "cacheWrite": scale * 1000,
        "reasoning": 0,
    }
    entry: dict[str, object] = {
        "type": "message",
        "timestamp": TS,
        "message": {**MSG, "usage": usage},
    }
    if entry_id is not None:
        entry["id"] = entry_id
    return entry


def _one_row(tmp_path: Path) -> dict[str, object]:
    doc = usfs.build([tmp_path / "sessions"], 24.0, now=NOW)
    assert doc["schema"] == usfs.SCHEMA
    (row,) = doc["rows"]
    return row


def test_forked_session_counts_parent_entries_once(tmp_path: Path) -> None:
    root = tmp_path / "sessions" / "slug"
    parent = root / "a-parent.jsonl"
    _write(parent, _session("root-1"), _call("e1", 1), _call("e2", 2))
    _write(
        root / "b-child.jsonl",
        _session("fork-1", parent),
        _call("e1", 1),
        _call("e2", 2),
        _call("e3", 3),
    )
    row = _one_row(tmp_path)
    assert row["requests"] == 3
    assert [row[cls] for cls in USAGE] == [6, 60, 600, 6000, 0]


def test_unrelated_roots_sharing_entry_id_both_count(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    _write(root / "a" / "one.jsonl", _session("sess-a"), _call("e1", 1))
    _write(root / "b" / "two.jsonl", _session("sess-b"), _call("e1", 2))
    row = _one_row(tmp_path)
    assert row["requests"] == 2
    assert (row["fresh_input"], row["output"]) == (1 + 2, 10 + 20)


def test_missing_parent_counts_child_normally(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    _write(
        root / "child.jsonl",
        _session("child-1", root / "gone.jsonl"),
        _call("e1", 1),
        _call("e2", 2),
    )
    row = _one_row(tmp_path)
    assert row["requests"] == 2
    assert (row["fresh_input"], row["output"]) == (1 + 2, 10 + 20)


def test_entries_without_ids_or_headers_are_not_deduplicated(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    _write(root / "a-noheader.jsonl", _call("e1", 1), _call("e1", 1))
    _write(root / "b-noid.jsonl", _session("sess-b"), _call(None, 1), _call(None, 1))
    row = _one_row(tmp_path)
    assert row["requests"] == 4
    assert row["fresh_input"] == 4
