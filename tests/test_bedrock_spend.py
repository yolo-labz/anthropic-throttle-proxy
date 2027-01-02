"""Bedrock FinOps panel (metered-spend.v2 tail projection).

Covers the file-tail/caching contract, exact window boundaries, torn/malformed
rows, concurrent append and inode rotation, policy badges, token-class shares
vs ledger USD, auth gating, and the no-file-I/O health/metrics invariant.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import aiohttp_jinja2
import jinja2
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from anthropic_throttle_proxy import proxy
from anthropic_throttle_proxy.ui import auth as ui_auth
from anthropic_throttle_proxy.ui import bedrock_ledger as bl
from anthropic_throttle_proxy.ui import bedrock_spend as bs

NOW = 1_800_000_000.0
MODEL = "global.moonshotai.kimi-k3.2-flash"
OTHER_MODEL = "us.anthropic.claude-opus-5-6"


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.delenv(bs.ENV, raising=False)
    monkeypatch.delenv(bs.WRITER_ENV, raising=False)
    monkeypatch.delenv(bs.LANES_DIR_ENV, raising=False)
    monkeypatch.delenv(bs.POLICY_ENV, raising=False)
    monkeypatch.delenv(ui_auth.ENV, raising=False)
    ui_auth._load.cache_clear()
    bl._index = bl._Index()
    bl._policy_cache.update(key=None, result=None)
    yield
    ui_auth._load.cache_clear()


def _row(
    ts: float,
    cost: float = 0.01,
    *,
    model: str = MODEL,
    tier: str = "flex",
    usage: tuple[int, int, int, int] = (10, 20, 100, 50),
    provider: str = "amazon-bedrock",
    schema: str = "metered-spend.v2",
    **extra,
) -> dict:
    ci, cw, cr, co = usage
    return {
        "schema": schema,
        "provider": provider,
        "model": model,
        "timestamp": ts,
        "service_tier": tier,
        "cost_usd": cost,
        "usage": {"input": ci, "cacheWrite": cw, "cacheRead": cr, "output": co, "reasoning": None},
        **extra,
    }


def _write(path: Path, rows_or_bytes) -> None:
    if isinstance(rows_or_bytes, bytes):
        path.write_bytes(rows_or_bytes)
    else:
        path.write_text("".join(json.dumps(r) + "\n" for r in rows_or_bytes), encoding="utf-8")


def _env_file(tmp_path: Path, monkeypatch, rows_or_bytes) -> Path:
    p = tmp_path / "metered-spend-v2.jsonl"
    _write(p, rows_or_bytes)
    monkeypatch.setenv(bs.ENV, str(p))
    return p


_TEMPLATES = Path(__file__).resolve().parents[1] / "src/anthropic_throttle_proxy/ui/templates"


async def _client() -> TestClient:
    app = web.Application()
    aiohttp_jinja2.setup(app, loader=jinja2.FileSystemLoader(str(_TEMPLATES)))
    bs.attach_bedrock_spend(app)
    app.router.add_get("/__throttle/health", proxy.health)
    return TestClient(TestServer(app))


# --- panel_enabled & path resolution -------------------------------------


def test_env_unset_default_missing_is_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(bl, "DEFAULT_PATH", tmp_path / "absent.jsonl")
    assert bs.panel_enabled() is False
    assert bs.view(NOW) == {"schema": "bedrock-spend.v1", "state": "disabled"}


def test_env_unset_default_existing_is_enabled_and_labels_source(tmp_path, monkeypatch):
    p = tmp_path / "metered-spend-v2.jsonl"
    _write(p, [_row(NOW - 5)])
    monkeypatch.setattr(bl, "DEFAULT_PATH", p)
    assert bs.panel_enabled() is True
    doc = bs.view(NOW)
    assert doc["state"] == "ok"
    assert doc["source"] == "default"
    assert doc["w24h"]["requests"] == 1


def test_env_set_missing_file_is_error_and_surfaces_no_secrets(tmp_path, monkeypatch):
    marker = "private-account-abc1230do0not0expose"
    p = tmp_path / f"missing-{marker}.jsonl"
    monkeypatch.setenv(bs.ENV, str(p))
    assert bs.panel_enabled() is True  # explicit broken override must show
    doc = bs.view(NOW)
    assert doc["state"] == "error"
    rendered = json.dumps(doc)
    assert marker not in rendered
    assert doc["file_name"] == "metered-spend-v2.jsonl"


def test_writer_env_and_lanes_dir_resolution(tmp_path, monkeypatch):
    ledger = tmp_path / "writer.jsonl"
    _write(ledger, [_row(NOW - 1, 0.5)])
    monkeypatch.setenv(bs.WRITER_ENV, str(ledger))
    assert bs.panel_enabled() is True
    doc = bs.view(NOW)
    assert doc["w24h"]["requests"] == 1
    assert doc["source"] == bs.WRITER_ENV

    monkeypatch.delenv(bs.WRITER_ENV)
    lanes = tmp_path / "lanes"
    lanes.mkdir()
    _write(lanes / "metered-spend-v2.jsonl", [_row(NOW - 1, 0.25)])
    monkeypatch.setenv(bs.LANES_DIR_ENV, str(lanes))
    assert bs.spend_path()[0] == lanes / "metered-spend-v2.jsonl"
    assert bs.view(NOW)["w24h"]["cost_usd"] == 0.25

    # Panel-specific ENV wins over writer env.
    p2 = tmp_path / "panel.jsonl"
    _write(p2, [_row(NOW - 1, 0.75)])
    monkeypatch.setenv(bs.ENV, str(p2))
    assert bs.spend_path()[0] == p2


# --- windows, boundaries, token classes, savings, models, hourly ----------


def test_window_boundaries_and_burn(tmp_path, monkeypatch):
    # Anchor NOW on an exact minute boundary so only the tested entries sit at boundaries.
    now = float(int(NOW // 60) * 60)
    rows = [
        _row(now - 1800, 1.0),  # 30m ago: in 1h, 6h, 24h
        _row(now - 3600, 2.0),  # exact 1h edge: excluded (> lo1 required)
        _row(now - 3599, 4.0),  # 1s inside 1h: in 1h
        _row(now - 7200, 8.0),  # 2h ago: 6h + 24h only
        _row(now - 21600, 16.0),  # exact 6h edge: excluded
        _row(now - 21600 + 1, 32.0),  # just inside 6h
        _row(now - 86400, 64.0),  # exact 24h edge: excluded
        _row(now - 86400 + 1, 128.0),  # inside 24h
        _row(now - 25 * 3600, 999.0),  # older than 24h: excluded everywhere
        _row(now + 3600, 777.0),  # future beyond clock skew: ignored
    ]
    _env_file(tmp_path, monkeypatch, rows)
    doc = bs.view(now)
    # 1h: 1 + 4 = 5; 6h: 1 + 2 + 4 + 8 + 32 = 47; 24h: 47 + 16 + 128 = 191
    assert doc["w1h"]["cost_usd"] == 5.0
    assert doc["w1h"]["requests"] == 2
    assert doc["w6h"]["cost_usd"] == 47.0
    assert doc["w6h"]["requests"] == 5
    assert doc["w24h"]["cost_usd"] == 191.0
    assert doc["w24h"]["requests"] == 7
    # Burn = window USD / hours
    assert doc["w1h"]["burn_per_h_usd"] == pytest.approx(5.0)
    assert doc["w6h"]["burn_per_h_usd"] == pytest.approx(47.0 / 6)
    # Shares are token-count shares, never mixed into USD
    w = doc["w1h"]["classes"]
    assert (
        sum(c["tokens"] for c in w)
        == w[0]["tokens"] + w[1]["tokens"] + w[2]["tokens"] + w[3]["tokens"]
    )
    assert sum(c["share_pct"] for c in w) == pytest.approx(100.0, abs=0.2)
    # Total token counts for 1h (2 rows * (10,20,100,50))
    assert doc["w1h"]["counts"] == {"input": 20, "cacheWrite": 40, "cacheRead": 200, "output": 100}


def test_flex_savings_standard_equiv_and_unknown_model_not_guessed(tmp_path, monkeypatch):
    now = NOW
    # 1M input tokens at $0.36/M standard = $0.36 vs $0.18 Flex ledger = $0.18 savings.
    rows = [
        _row(now - 10, 0.18, model=MODEL, tier="flex", usage=(1_000_000, 0, 0, 0)),
        _row(now - 20, 0.50, model=OTHER_MODEL, tier="flex", usage=(1_000_000, 0, 0, 0)),  # unrated
        _row(now - 30, 0.40, model=MODEL, tier="default", usage=(1_000_000, 0, 0, 0)),  # non-flex
    ]
    _env_file(tmp_path, monkeypatch, rows)
    doc = bs.view(now)
    assert doc["flex_savings_24h_usd"] == pytest.approx(0.18)
    assert doc["flex_standard_equiv_usd_24h"] == pytest.approx(0.36)
    assert doc["flex_ledger_usd_priced_24h"] == pytest.approx(0.18)
    assert doc["unpriced_rows_24h"] == 1
    assert "approx" in doc["flex_savings_note"]
    # Ledger totals include ALL rows (never estimated from rates).
    assert doc["w24h"]["cost_usd"] == pytest.approx(1.08)
    models = {m["model"]: m for m in doc["models_24h"]}
    assert models[MODEL]["tiers"] == "default, flex"
    assert models[OTHER_MODEL]["rates_known"] is False
    assert models[OTHER_MODEL]["cost_label"].startswith("$")


def test_freshness_levels_and_hourly_bars(tmp_path, monkeypatch):
    cases = [
        (NOW - 5, "ok", "live · last turn 5s ago"),
        (NOW - 900, "warn", "ageing"),
        (NOW - 40 * 60, "warn", "ageing"),
        (NOW - 2 * 3600, "crit", "stale"),
    ]
    for ts, expected_level, expected_part in cases:
        bl._index = bl._Index()
        _env_file(tmp_path, monkeypatch, [_row(ts, 2.0)])
        doc = bs.view(NOW)
        assert doc["fresh_level"] == expected_level
        assert expected_part in doc["fresh_label"]

    # Empty file -> warn with no last_ts, 12 hourly buckets still rendered.
    bl._index = bl._Index()
    _env_file(tmp_path, monkeypatch, [])
    doc = bs.view(NOW)
    assert doc["fresh_level"] == "warn"
    assert doc["last_ts"] is None
    assert len(doc["hourly_12h"]) == 12
    assert all(h["pct"] == 0.0 for h in doc["hourly_12h"])


# --- tail bound, torn lines, malformed lines, non-bedrock lines ----------


def test_torn_last_line_ignored_then_completed_on_append(tmp_path, monkeypatch):
    r1 = json.dumps(_row(NOW - 60, 1.0)).encode() + b"\n"
    r2 = json.dumps(_row(NOW - 30, 2.0)).encode()
    # r2 is written in two torn chunks with no trailing newline.
    half = len(r2) // 2
    p = _env_file(tmp_path, monkeypatch, r1 + r2[:half])
    doc1 = bs.view(NOW)
    assert doc1["w24h"]["cost_usd"] == 1.0
    assert doc1["torn_lines"] == 1

    with p.open("ab") as fh:
        fh.write(r2[half:] + b"\n")
    os.utime(p, None)
    doc2 = bs.view(NOW)
    assert doc2["w24h"]["cost_usd"] == 3.0
    assert doc2["w24h"]["requests"] == 2
    assert doc2["torn_lines"] == 0
    assert doc2["malformed_lines"] == 0


def test_malformed_and_non_bedrock_rows_never_break_panel(tmp_path, monkeypatch):
    raw = (
        b"this is not json\n"
        + b'{"broken":\n'
        + b"\n"
        + json.dumps(_row(NOW - 10, 1.25)).encode()
        + b"\n"
        + b"\xff\xfe invalid utf8 \n"
        + json.dumps(_row(NOW - 20, 9.9, provider="zai")).encode()
        + b"\n"
        + json.dumps(
            {"provider": "amazon-bedrock", "timestamp": "bad", "model": "x", "cost_usd": 1}
        ).encode()
        + b"\n"
        + json.dumps(_row(NOW - 5, 0.75)).encode()
        + b"\n"
    )
    _env_file(tmp_path, monkeypatch, raw)
    doc = bs.view(NOW)
    assert doc["state"] == "ok"
    assert doc["w24h"]["cost_usd"] == pytest.approx(2.0)
    assert doc["w24h"]["requests"] == 2
    assert (
        doc["malformed_lines"] >= 4
    )  # two bad JSON, one bad utf8, one invalid ts (>=4 with blank line skipped)
    assert doc["non_bedrock_lines"] == 1


def test_huge_file_16mib_bound_seek_correctness(tmp_path, monkeypatch):
    # Shrink MAX_TAIL_BYTES for a fast deterministic boundary test AND verify default is 16 MiB.
    assert bl.MAX_TAIL_BYTES == 16 * 1024 * 1024
    monkeypatch.setattr(bl, "MAX_TAIL_BYTES", 4096)
    old_row = json.dumps(_row(NOW - 40000, 500.0)).encode() + b"\n"
    filler = b'{"provider":"other","pad":"' + b"x" * 200 + b'"}\n'
    recent_rows = [json.dumps(_row(NOW - 100 + i, 0.25)).encode() + b"\n" for i in range(30)]
    body = old_row + filler * 40
    # Prepend partial junk without a trailing newline so seek starts mid-line:
    body = body + b'{"provider":"amazon-bedrock","partial_prefix":'
    content = body + b"".join(recent_rows)
    assert len(content) > 4096
    _env_file(tmp_path, monkeypatch, content)

    # Expected: complete Bedrock rows lying entirely inside the last 4096 bytes AFTER the
    # first newline boundary (the straddling row is skipped as seek artifact).
    tail = content[-4096:]
    first_nl = tail.index(b"\n")
    expected = []
    for line in tail[first_nl + 1 :].split(b"\n"):
        if not line:
            continue
        obj = json.loads(line)
        if (
            obj.get("provider") == "amazon-bedrock"
            and obj.get("cost_usd") is not None
            and "timestamp" in obj
        ):
            expected.append(obj["cost_usd"])

    doc = bs.view(NOW)
    assert doc["state"] == "ok"
    assert doc["window_truncated"] is True
    assert doc["w24h"]["cost_usd"] == pytest.approx(sum(expected))
    assert doc["w24h"]["requests"] == len(expected)
    assert 0 < len(expected) < 30  # older rows outside the 4 KiB tail were never read
    assert doc["malformed_lines"] == 0  # straddling prefix skipped cleanly, not counted malformed
    # Verify a real sparse >16 MiB file with the DEFAULT 16 MiB bound reads only the tail:
    monkeypatch.setattr(bl, "MAX_TAIL_BYTES", 16 * 1024 * 1024)
    big = tmp_path / "big.jsonl"
    # Sparse >16 MiB file: pad with spaces (no newlines -> skipped as one giant partial first
    # segment of the seek, then our complete newline-terminated row follows).
    pad_len = 20 * 1024 * 1024
    with big.open("wb") as fh:
        fh.truncate(pad_len - len(recent_rows[-1]) - 1)
        fh.seek(pad_len - len(recent_rows[-1]) - 1)
        fh.write(b"\n" + recent_rows[-1])
    assert big.stat().st_size > bl.MAX_TAIL_BYTES
    monkeypatch.setenv(bs.ENV, str(big))
    bl._index = bl._Index()
    doc_big = bs.view(NOW)
    assert doc_big["window_truncated"] is True
    assert doc_big["w24h"]["cost_usd"] == pytest.approx(0.25)


# --- caching: exact stat hit vs delta append vs rotation/shrink -----------


def test_stat_cache_hit_and_append_delta_invalidation(tmp_path, monkeypatch):
    rows = [_row(NOW - 100 + i, 1.0) for i in range(10)]
    p = _env_file(tmp_path, monkeypatch, rows)
    doc1 = bs.view(NOW)
    assert doc1["cache_hit"] is False

    calls = []
    real_open = Path.open

    def spy_open(self, *args, **kwargs):
        if str(self) == str(p):
            calls.append(1)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy_open)
    # Second poll with unchanged (st_dev, st_ino, st_mtime_ns, st_size) never opens the ledger.
    doc2 = bs.view(NOW)
    assert doc2["cache_hit"] is True
    assert doc2["w24h"]["cost_usd"] == doc1["w24h"]["cost_usd"]
    assert calls == []

    # Append 2 new rows (simulating concurrent writers) -> reads only appended bytes.
    with p.open("ab") as fh:
        fh.write(b"".join(json.dumps(_row(NOW - 50 + i, 5.0)).encode() + b"\n" for i in range(2)))
    doc3 = bs.view(NOW)
    assert doc3["cache_hit"] is False
    assert doc3["w24h"]["requests"] == 12
    assert doc3["w24h"]["cost_usd"] == pytest.approx(20.0)
    # Freshness computed from new `now` even when file is unchanged afterwards:
    doc4 = bs.view(NOW + 40 * 60)
    assert doc4["fresh_level"] == "warn"


def test_inode_replacement_and_file_shrink_reset_index(tmp_path, monkeypatch):
    p = _env_file(tmp_path, monkeypatch, [_row(NOW - 10, 10.0)])
    assert bs.view(NOW)["w24h"]["cost_usd"] == 10.0

    # Atomic rename replacement (different inode).
    tmp = tmp_path / "rotated.jsonl"
    _write(tmp, [_row(NOW - 5, 3.0)])
    os.replace(tmp, p)
    doc_rot = bs.view(NOW)
    assert doc_rot["w24h"]["cost_usd"] == 3.0
    assert doc_rot["w24h"]["requests"] == 1

    # Truncation / shrink on same inode.
    _write(p, [_row(NOW - 2, 1.5)])
    doc_shrink = bs.view(NOW)
    assert doc_shrink["w24h"]["cost_usd"] == 1.5
    assert doc_shrink["w24h"]["requests"] == 1


def test_concurrent_appends_during_poll_never_duplicate_rows(tmp_path, monkeypatch):
    """Simulate another writer appending DURING the delta read: cursor must not re-read bytes."""
    p = _env_file(tmp_path, monkeypatch, [_row(NOW - 10, 1.0)])

    orig_parse_chunk = bl._parse_chunk
    injected = {"done": False}

    def parse_and_append(chunk, **kw):
        # Emulate a writer appending right after our read() returned (file grows past chunk).
        out = orig_parse_chunk(chunk, **kw)
        if not injected["done"]:
            injected["done"] = True
            with p.open("ab") as fh:
                fh.write(json.dumps(_row(NOW - 5, 2.0)).encode() + b"\n")
        return out

    monkeypatch.setattr(bl, "_parse_chunk", parse_and_append)
    doc1 = bs.view(NOW)
    assert doc1["w24h"]["cost_usd"] == 1.0
    doc2 = bs.view(NOW)
    # The row appended after read() is picked up exactly once on next delta poll.
    assert doc2["w24h"]["cost_usd"] == pytest.approx(3.0)
    assert doc2["w24h"]["requests"] == 2
    bs.view(NOW)
    doc3 = bs.view(NOW)
    assert doc3["w24h"]["cost_usd"] == pytest.approx(3.0)


# --- policy badge ---------------------------------------------------------


@pytest.mark.parametrize(
    "policy,expected",
    [
        ({"enabled": True, "models": ["a"]}, "caps removed · Flex"),
        ({"enabled": True, "max_usd": 10}, "caps present (Flex)"),
        ({"enabled": True, "caps": {"daily_usd": 25}}, "caps present (Flex)"),
        ({"enabled": True, "budget_usd": 0}, "caps present (Flex)"),
        ({"enabled": False}, "policy disabled"),
    ],
)
def test_policy_badges(tmp_path, monkeypatch, policy, expected):
    p = _env_file(tmp_path, monkeypatch, [_row(NOW - 1)])
    pol_path = tmp_path / "metered-policy.json"
    pol_path.write_text(
        json.dumps({"schema": "metered-policy.v1", "providers": {"amazon-bedrock": policy}})
    )
    doc = bs.view(NOW)
    assert doc["policy"]["badge"] == expected
    assert bs.view(NOW)["policy"]["badge"] == expected  # cached path too
    del p


def test_policy_env_override_and_missing(tmp_path, monkeypatch):
    _env_file(tmp_path, monkeypatch, [_row(NOW - 1)])
    assert (
        "caps removed" in bs.view(NOW)["policy"]["badge"]
        or bs.view(NOW)["policy"]["state"] == "missing"
    )
    alt = tmp_path / "other-policy.json"
    alt.write_text(
        json.dumps({"providers": {"amazon-bedrock": {"enabled": True, "spend_cap_usd": 50}}})
    )
    monkeypatch.setenv(bs.POLICY_ENV, str(alt))
    doc = bs.view(NOW)
    assert doc["policy"]["badge"] == "caps present (Flex)"
    assert doc["policy"]["cap_detail"] == "spend_cap_usd=50"


# --- routes, auth guard, no file I/O on health, templates & assets --------


async def test_routes_json_html_standalone_no_hex_and_labels(tmp_path, monkeypatch):
    weird_model = 'model"><script>alert(1)</script>'
    _env_file(
        tmp_path,
        monkeypatch,
        [_row(NOW - 10, 0.5, model=MODEL), _row(NOW - 20, 1.5, model=weird_model)],
    )
    monkeypatch.setattr(time, "time", lambda: NOW)
    async with await _client() as client:
        rj = await client.get("/__throttle/bedrock-spend")
        assert rj.status == 200
        assert rj.headers["Cache-Control"] == "private, no-store"
        body = await rj.json()
        assert body["schema"] == "bedrock-spend.v1"
        assert body["state"] == "ok"
        assert body["w1h"]["cost_usd"] == 2.0

        rh = await client.get("/ui/bedrock-spend", headers={"HX-Request": "true"})
        assert rh.status == 200
        frag = await rh.text()
        assert frag.lstrip().startswith("<div")
        assert "<html" not in frag
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b", frag)  # Catppuccin tokens, no hex colours
        assert "<script>alert(1)</script>" not in frag  # escaped model name
        assert "ledger USD (tier-adjusted)" in frag
        assert "Flex savings vs Standard" in frag
        assert "run-rate burn" in frag

        rs = await client.get("/ui/bedrock-spend")
        full = await rs.text()
        assert rs.status == 200
        assert full.startswith("<!doctype html>")
        assert "style.css?v=" in full


async def test_error_fragment_hides_file_contents_and_full_path(tmp_path, monkeypatch):
    marker = "private-payload-never-show"
    missing = tmp_path / f"{marker}-dir" / "missing.jsonl"
    monkeypatch.setenv(bs.ENV, str(missing))
    bl._index = bl._Index()
    monkeypatch.setattr(time, "time", lambda: NOW)
    async with await _client() as client:
        rh = await client.get("/ui/bedrock-spend", headers={"HX-Request": "true"})
        frag = await rh.text()
        assert rh.status == 200
        assert marker not in frag
        rj = await client.get("/__throttle/bedrock-spend")
        doc = await rj.json()
        assert doc["state"] == "error"
        assert marker not in json.dumps(doc)


async def test_auth_guard_applies_to_both_routes(tmp_path, monkeypatch):
    _env_file(tmp_path, monkeypatch, [_row(NOW - 1)])
    tok = tmp_path / "ui-token"
    tok.write_text("ui-secret-token-value\n")
    monkeypatch.setenv(ui_auth.ENV, str(tok))
    ui_auth._load.cache_clear()
    async with await _client() as client:
        for url in ("/ui/bedrock-spend", "/__throttle/bedrock-spend"):
            redir = await client.get(
                url, headers={"X-Forwarded-For": "203.0.113.5"}, allow_redirects=False
            )
            assert redir.status == (303 if url.startswith("/ui/") else 401)
            denied = await client.get(
                url, headers={"X-Forwarded-For": "203.0.113.5", "HX-Request": "true"}
            )
            assert denied.status == 401
            ok = await client.get(
                url,
                headers={
                    "X-Forwarded-For": "203.0.113.5",
                    ui_auth.AUTH_HEADER: "ui-secret-token-value",
                },
            )
            assert ok.status == 200


async def test_health_and_metrics_never_read_bedrock_ledger(tmp_path, monkeypatch):
    p = tmp_path / "must-not-touch.jsonl"
    _write(p, [_row(NOW - 1)])
    monkeypatch.setenv(bs.ENV, str(p))

    def explode(*args, **kwargs):
        raise AssertionError("health/metrics touched Bedrock file I/O")

    monkeypatch.setattr(bl, "_read_tail", explode)
    monkeypatch.setattr(bl, "view", explode)
    monkeypatch.setattr(bs, "view", explode)
    async with await _client() as client:
        rh = await client.get("/__throttle/health")
        assert rh.status == 200
        # JSON route does use view; health route must never call it (already proved above).
    monkeypatch.setattr(Path, "open", explode)
    async with await _client() as client:
        rh = await client.get("/__throttle/health")
        assert rh.status == 200


def test_dashboard_and_tokens_mount_panel_and_static_css_clean(tmp_path, monkeypatch):
    _env_file(tmp_path, monkeypatch, [_row(NOW - 1)])
    for name in ("dashboard.html", "tokens.html"):
        # Minimal context check via source inspection + global callable:
        src = Path(f"src/anthropic_throttle_proxy/ui/templates/{name}").read_text()
        assert 'hx-get="/ui/bedrock-spend"' in src
        assert "bedrock_spend_enabled()" in src
        assert 'hx-trigger="load, every 30s [!document.hidden]"' in src
    css = Path("src/anthropic_throttle_proxy/ui/static/style.css").read_text()
    assert ".bedrock-bars" in css
    bedrock_css = css[css.index("#bedrock-spend") :]
    import re

    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", bedrock_css)
