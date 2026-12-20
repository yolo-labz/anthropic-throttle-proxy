"""THRVIZ-033 input, served: /ui/observatory shows a specific forecast outcome.

Before this change nothing supplied ``quota_history``, so the page always said
"Unavailable: quota history not supplied". These tests drive the real aiohttp
app with a synthetic meter file and an injected clock.
"""

import pytest
import quota_meter_fixture as fx
from quota_meter_fixture import (
    now_after,
    rising,
    row,
    served_forecast,
    stable,
    write,
)

from anthropic_throttle_proxy.ui import observatory_quota_inputs as quota

isolated = fx.isolated  # autouse fixture shared with the account tests


async def test_admitted_stable_series_shows_an_estimate(tmp_path):
    rows = rising(130, base=0.10)
    write(tmp_path / "m.jsonl", rows)
    section = await served_forecast(tmp_path / "m.jsonl", now=now_after(rows), account=stable)
    assert "Estimated seconds to exhaustion after observation:" in section
    assert "quota history not supplied" not in section
    assert "Observed reset:" in section


async def test_default_source_local_series_shows_the_specific_scope_reason(tmp_path):
    rows = rising(130)
    write(tmp_path / "m.jsonl", rows)
    section = await served_forecast(tmp_path / "m.jsonl", now=now_after(rows))
    assert "Unavailable: account scope unbound." in section
    assert "quota history not supplied" not in section


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda rows: rows[:40], "insufficient fit span"),
        (lambda rows: rows[:100] + rows[106:], "observation gap"),
        (
            lambda rows: (
                rows[:100] + [row(rows[99]["sampled_at"] + 1, 0.5, bearer="x")] + rows[100:]
            ),
            "multiple accounts",
        ),
        (lambda rows: rows[:100] + [r | {"reset_7d": 1.9e9} for r in rows[100:]], "window reset"),
    ],
    ids=["short", "gap", "two-accounts", "reset"],
)
async def test_doubtful_series_shows_its_specific_reason(tmp_path, mutate, expected):
    rows = mutate(rising(130, base=0.10))
    write(tmp_path / "m.jsonl", rows)
    section = await served_forecast(tmp_path / "m.jsonl", now=now_after(rows), account=stable)
    assert f"Unavailable: {expected}." in section
    assert "Estimated seconds" not in section


async def test_repeated_reading_explains_why_there_is_no_forecast(tmp_path):
    rows = rising(130, base=0.10)
    rows[-1]["duplicate_sample"] = True
    write(tmp_path / "m.jsonl", rows)
    section = await served_forecast(tmp_path / "m.jsonl", now=now_after(rows), account=stable)
    assert "Repeated readings cannot establish a usage rate" in section
    assert "Estimated seconds" not in section


async def test_stale_meter_shows_stale_history(tmp_path):
    rows = rising(130, base=0.10)
    write(tmp_path / "m.jsonl", rows)
    section = await served_forecast(
        tmp_path / "m.jsonl", now=now_after(rows) + 1000, account=stable
    )
    assert "Unavailable: stale history." in section


async def test_missing_meter_log_shows_its_reason(tmp_path):
    section = await served_forecast(tmp_path / "absent.jsonl", now=1.0)
    assert "Unavailable: meter history absent." in section


@pytest.mark.parametrize("value", ["off", "0", ""])
async def test_switch_off_keeps_the_old_text(tmp_path, monkeypatch, value):
    monkeypatch.setenv(quota.ENV, value)
    rows = rising(130, base=0.10)
    write(tmp_path / "m.jsonl", rows)
    section = await served_forecast(tmp_path / "m.jsonl", now=now_after(rows), account=stable)
    assert "Unavailable: quota history not supplied." in section
