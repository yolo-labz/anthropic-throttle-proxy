"""Per-request usage ledger: row shape, off switch, refusal rows, writer safety."""

import json
import time

import pytest

from anthropic_throttle_proxy import config
from anthropic_throttle_proxy import usage_ledger as ul


def _sse(*events):
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


START = {
    "type": "message_start",
    "message": {
        "usage": {
            "input_tokens": 10,
            "output_tokens": 1,
            "cache_read_input_tokens": 5,
            "cache_creation_input_tokens": 2,
        }
    },
}
DELTA = {"type": "message_delta", "usage": {"output_tokens": 42}}
_TAIL_9000 = _sse({"type": "message_delta", "usage": {"output_tokens": 9000}}).decode()
BLOCK = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "x"}}
MESSAGE = b'{"type":"message","id":"msg_a","stop_reason":"end_turn"}'
START_A = {"type": "message_start", "message": {"id": "msg_a"}}
START_B = {"type": "message_start", "message": {"id": "msg_b"}}
STOP = {"type": "message_stop"}
ERROR = {"type": "error", "error": {"type": "api_error"}}


def _wait_for_writes(path, before, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = ul.stats()
        if s["written"] + s["write_errors"] > before:
            return
        time.sleep(0.01)
    raise AssertionError("ledger writer did not drain")


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "usage-ledger.jsonl"
    monkeypatch.setattr(ul, "default_path", lambda: path)
    monkeypatch.setattr(config, "USAGE_LEDGER_MODE", "observe")
    return path


def _rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_fixture_sse_yields_exactly_one_row_with_counts(ledger):
    body = _sse(START, BLOCK, BLOCK, DELTA)
    before = ul.stats()["written"] + ul.stats()["write_errors"]
    ul.record(bearer="abcd1234", model="claude-opus-5", project="p1", status=200, captured=body)
    _wait_for_writes(ledger, before)
    rows = _rows(ledger)
    assert len(rows) == 1
    row = rows[0]
    assert row["bearer"] == "abcd1234"
    assert row["project"] == "p1"
    assert (row["input"], row["output"], row["cacheRead"], row["cacheWrite"]) == (10, 42, 5, 2)
    assert row["usage_complete"] is True
    assert "text" not in json.dumps(row)  # never prompt content


def test_refusal_writes_status_row_without_usage(ledger):
    body = b'{"type":"error","error":{"type":"rate_limit_error","message":"Error"}}'
    before = ul.stats()["written"] + ul.stats()["write_errors"]
    ul.record(bearer="abcd1234", model="claude-opus-5", project=None, status=429, captured=body)
    _wait_for_writes(ledger, before)
    (row,) = _rows(ledger)
    assert row["status"] == 429
    assert row["project"] == "_direct"
    assert "output" not in row and "input" not in row


def test_elapsed_ms_is_recorded_only_when_given(ledger):
    body = b'{"type":"error","error":{"type":"invalid_request_error","message":"x"}}'
    before = ul.stats()["written"] + ul.stats()["write_errors"]
    ul.record(
        bearer="abcd1234", model="m", project="p", status=499, captured=body, elapsed_ms=291_437
    )
    ul.record(bearer="abcd1234", model="m", project="p", status=499, captured=body, elapsed_ms=-5)
    ul.record(bearer="abcd1234", model="m", project="p", status=499, captured=body)
    deadline = time.time() + 3.0
    while ul.stats()["written"] + ul.stats()["write_errors"] < before + 3:
        assert time.time() < deadline, "ledger writer did not drain"
        time.sleep(0.01)
    rows = _rows(ledger)
    assert [row.get("elapsed_ms") for row in rows] == [291_437, 0, None]
    assert "elapsed_ms" not in rows[2]  # rows from older callers keep their shape


def test_off_writes_nothing(ledger, monkeypatch):
    monkeypatch.setattr(config, "USAGE_LEDGER_MODE", "off")
    ul.record(bearer="abcd1234", model="m", project=None, status=200, captured=_sse(START, DELTA))
    time.sleep(0.2)
    assert not ledger.exists()


@pytest.mark.parametrize(
    ("captured", "tail", "expected"),
    [
        pytest.param(MESSAGE, None, True, id="json"),
        pytest.param(b'{"type":"message","id":"msg_a"}', None, False, id="no-stop-reason"),
        pytest.param(_sse(START_A, STOP), None, True, id="sse"),
        pytest.param(bytearray(_sse(START_A)), _sse(DELTA, STOP).decode(), True, id="tail-stop"),
        pytest.param(_sse(START_A, ERROR, STOP), None, False, id="error-before-stop"),
        pytest.param(_sse(START_A, STOP), _sse(ERROR).decode(), False, id="error-after-stop"),
        pytest.param(_sse(START_A), _sse(START_B, STOP).decode(), False, id="conflicting-ids"),
        pytest.param(_sse(START, STOP), None, False, id="missing-id"),
        pytest.param(_sse(START_A, DELTA), None, False, id="usage-without-stop"),
        pytest.param(b"", None, False, id="status-alone"),
    ],
)
def test_normal_inference_without_ledger(ledger, monkeypatch, captured, tail, expected):
    monkeypatch.setattr(config, "USAGE_LEDGER_MODE", "off")
    queued = []
    monkeypatch.setattr(ul, "_enqueue", queued.append)

    normal = ul.is_normal_inference(
        status=200, captured=captured, tail=tail, eof=True, stream_error=False
    )
    assert normal is expected
    assert not queued
    assert not ledger.exists()


@pytest.mark.parametrize(
    ("status", "eof", "stream_error", "expected"),
    [
        (299, True, False, True),
        (199, True, False, False),
        (300, True, False, False),
        (503, True, False, False),
        (200, None, False, False),
        (200, False, False, False),
        (200, True, None, False),
        (200, True, True, False),
    ],
)
def test_normal_inference_requires_clean_transport(status, eof, stream_error, expected):
    normal = ul.is_normal_inference(
        status=status, captured=MESSAGE, tail=None, eof=eof, stream_error=stream_error
    )
    assert normal is expected


def test_writer_failure_never_raises(ledger, monkeypatch):
    def boom(path, rows):
        raise OSError("disk full")

    monkeypatch.setattr(ul, "write_rows", boom)
    before = ul.stats()["write_errors"]
    ul.record(bearer="abcd1234", model="m", project=None, status=200, captured=_sse(START, DELTA))
    deadline = time.time() + 3
    while ul.stats()["write_errors"] == before and time.time() < deadline:
        time.sleep(0.01)
    assert ul.stats()["write_errors"] > before


def test_output_is_final_cumulative_value_from_tail(ledger):
    # Head capture (1 MiB) holds message_start only; the terminal message_delta
    # sits in the tail. Output must be the tail's 9000, not the head's 1.
    head = _sse(START, BLOCK)
    tail = _TAIL_9000
    counts, complete = ul.parse_usage(head, tail)
    assert counts["output"] == 9000
    assert counts["input"] == 10
    assert complete is True


def test_mutant_snapshot_at_message_start_fails(ledger):
    # Mutant: a row written before the stream ends reads output_tokens=1.
    counts, complete = ul.parse_usage(_sse(START, BLOCK))
    assert counts["output"] != 42
    assert complete is False


def test_non_stream_json_body(ledger):
    body = json.dumps(
        {"type": "message", "usage": {"input_tokens": 3, "output_tokens": 7}}
    ).encode()
    counts, complete = ul.parse_usage(body)
    assert counts == {"input": 3, "output": 7, "cacheRead": 0, "cacheWrite": 0}
    assert complete is True


def test_unknown_mode_fails_closed():
    assert ul.parse_mode("observe") == "observe"
    assert ul.parse_mode("ON") == "off"
    assert ul.parse_mode(None) == "off"


def test_record_uses_tail_for_overflowed_stream(ledger):
    head = _sse(START, BLOCK)
    tail = _TAIL_9000
    before = ul.stats()["written"] + ul.stats()["write_errors"]
    ul.record(bearer="abcd1234", model="m", project=None, status=200, captured=head, tail=tail)
    _wait_for_writes(ledger, before)
    (row,) = _rows(ledger)
    assert row["output"] == 9000
    assert row["usage_complete"] is True


@pytest.fixture
async def handler_rows(monkeypatch, proxy_admission_app):
    """``client`` bound to the real handler and the ledger ``rows`` it queues.

    The forwarder is stubbed to answer 499, so each ``POST /v1/messages`` reaches
    ``_finalize`` and its row without any upstream.
    """
    from _free_lane_env import patch_admission
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from anthropic_throttle_proxy import proxy

    patch_admission(
        monkeypatch,
        UPSTREAM="http://127.0.0.1:9",
        CENTRAL_URL="",
        QUEUE_MODE="fair",
        MAX_CONCURRENT=4,
        AIMD_INITIAL_CONCURRENT=4,
        PRIORITY_RESERVE_SLOTS=0,
        RATE_PUSHBACK_RETRIES=0,
        MIN_DISPATCH_GAP_S=0,
        QUEUE_MAX_WAIT_S=3,
    )
    rows: list[dict] = []
    monkeypatch.setattr(config, "USAGE_LEDGER_MODE", "observe")
    monkeypatch.setattr(ul, "_enqueue", rows.append)

    async def fake_forward(request, headers, body, path, via, url, _timeout, attempt, *_a, **_k):
        attempt.final_status = 499
        return web.Response(status=499)

    monkeypatch.setattr(proxy, "_forward_with_retry", fake_forward)
    async with TestClient(TestServer(proxy_admission_app)) as client:
        yield client, rows


async def test_finalize_writes_dispatch_elapsed_ms(handler_rows):
    """The real handler passes its dispatch-to-finish time into the row."""
    client, rows = handler_rows
    await client.post("/v1/messages", data=b'{"model":"claude-opus-5-5"}', headers={})
    (row,) = rows
    assert row["status"] == 499
    assert isinstance(row["elapsed_ms"], int) and 0 <= row["elapsed_ms"] < 60_000


async def test_seat_is_recorded_only_when_the_request_names_one(handler_rows):
    """The seat the ``done`` log line prints is on the row; no usable header, no key."""
    client, rows = handler_rows
    body = b'{"model":"claude-opus-5-5"}'
    await client.post(
        "/v1/messages", data=body, headers={"x-anthropic-throttle-seat": "side-projects/w4v/pa"}
    )
    await client.post("/v1/messages", data=body, headers={})
    labelled, bare = rows
    assert labelled["seat"] == "side-projects/w4v/pa"
    assert "seat" not in bare
