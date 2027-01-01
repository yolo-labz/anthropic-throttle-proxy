"""Per-request quota ledger: one JSONL row per ``/v1/messages`` attempt.

Measurement only. ``THROTTLE_USAGE_LEDGER=off|observe`` (default ``off``,
configured through ``config.USAGE_LEDGER_MODE``). Observation never changes
wire bytes, headers, limiters or admission decisions.

Why: the minute meter gives 1-point steps per account and no request-level
attribution, so a utilisation-per-token model cannot be fitted. Each row ties
the upstream ``usage`` counts to the bearer hash, model and project that sent
the request.

Row shape (never prompt content, never a token)::

    {"epoch", "bearer", "model", "project", "seat"?, "status", "session"?, "elapsed_ms"?,
     "usage_complete"?, "input", "output", "cacheRead", "cacheWrite"?}

* ``seat`` is the sanitized ``x-anthropic-throttle-seat`` label the ``done`` log line
  prints. The key is absent when the request carried no usable seat.
* ``elapsed_ms`` is dispatch-to-finish time (queue wait excluded), the same
  span as the ``done`` log line. It lets a reader tell a request cut at a client
  deadline (a 499 near 300 s) from a quick cancel without joining the journal.

* Observed token counts can include aborted, possibly billed work. They are
  lower bounds, not useful native completions or a billing guarantee.
* ``response_id_hash`` is SHA256 of the actual upstream message ID, never a
  client identity, authorization or idempotency key. Central relay accounts
  remain unknown; only actual direct-egress auth identifies the selected account.
* ``settlement`` separates terminal+EOF from errors and incomplete evidence;
  a native normal terminal must still be joined independently by response ID.
* ``output`` is the LAST cumulative ``message_delta`` value, not a sum.
  ``usage_complete`` is False when the terminal ``message_delta`` was not in
  the captured bytes (capture is capped at 1 MiB); the counts are then lower
  bounds.

Attempt correlation (``THROTTLE_ATTEMPT_ID_CAPTURE=observe``, needs the ledger on, default off):
a row is one GATEWAY REQUEST. It may hold several PHYSICAL upstream HTTP attempts (a held
429 retried, a direct fallback). Added fields, all content-free:

* ``gateway_request_id`` random hex made by the gateway; the only id the gateway itself owns.
* ``attempt_binding`` how the client claim ended: ``missing`` | ``invalid`` | ``repeated`` (the
  header twice, same value) | ``conflicting`` (twice, different values) | ``replayed`` (valid
  UUID already seen in this process window) | ``claimed`` (one well-formed, first-seen value).
* ``x_pi_attempt_id`` the value, only for ``claimed``. A client header is a CLAIM: nothing here
  authenticates the producer. A join needs independent evidence, i.e. the same
  ``provider_request_id`` on the producer's row. Any id that appears in more than one row joins
  nothing (rows written before a replay cannot be rewritten).
* ``physical_attempts`` upstream sends counted for this request; ``upstream_responses`` how many
  answered; ``retry_observed`` is ``physical_attempts > 1``.
* ``provider_request_ids`` one entry per response (``null`` where the header was absent or not
  ``req_...``); ``provider_request_id`` only when exactly one send, one response and the egress
  was direct, else ``null``.

No account, reset or timestamp inference is added; ``bearer`` stays the opaque hash and reset
provenance stays absent.

Off the hot path: ``record`` only parses the already-captured bytes and calls
``put_nowait``. A daemon thread does the file I/O, so the event loop never
waits on disk. A full queue can drop a row. A write exception counts its batch
and unconfirmed rows (a partial append is possible); neither affects the response.

ponytail: one size cap with one ``.1`` generation, as in meter_recorder.
Upgrade path: dated rotation if more than two generations are needed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import queue
import re
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path

from aiohttp import web

from . import config
from .ratelimit import _bearer_id, inflate_capture

log = logging.getLogger(__name__)

MODES = ("off", "observe")
MAX_BYTES = 64 * 1024 * 1024
_QUEUE_MAX = 4096
_BATCH = 256
CAPTURE_KEY = web.RequestKey("usage_ledger.upstream_capture", dict)
ATTEMPT_KEY = web.RequestKey("usage_ledger.attempt_correlation", dict)
ATTEMPT_HEADER = "x-pi-attempt-id"
_UUID4 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_PROVIDER_ID = re.compile(r"^req_[A-Za-z0-9]{8,64}$")
_SEEN_MAX = 8192
_MAX_RESPONSES = 8
# Match the bounded buffers in the two forwarding paths.
_HEAD_BYTES = 1024 * 1024
_TAIL_BYTES = 64 * 1024
_seen_ids: OrderedDict[str, None] = OrderedDict()
_seen_lock = threading.Lock()


def save_capture(request, upstream, captured: bytearray, tail: bytearray, error: bool) -> None:
    """Keep existing bounded upstream buffers across aborts; never touch wire bytes."""
    try:
        url = str(getattr(upstream, "url", ""))
        central, direct = config.CENTRAL_URL.rstrip("/"), config.UPSTREAM.rstrip("/")
        via = "unknown"
        if central and url.startswith(central + "/"):
            via = "central"
        elif direct and url.startswith(direct + "/"):
            via = "direct"
        request[CAPTURE_KEY] = {
            "captured": captured,
            "tail": tail.decode("utf-8", "replace"),
            "eof": getattr(upstream.content, "at_eof", lambda: None)(),
            "error": error,
            "via": via,
            # Actual server-sent auth after routing, never caller identity headers.
            "bearer": _bearer_id(upstream.request_info.headers) if via == "direct" else None,
        }
    except Exception:  # observation must never change response/error behavior
        _stats["dropped"] += 1


def _events(text: str, *, strict: bool = False):
    for frame in text.replace("\r\n", "\n").split("\n\n"):
        data = "\n".join(
            line[5:].lstrip(" ") for line in frame.splitlines() if line.startswith("data:")
        )
        if not data:  # Empty frames and keepalive comments.
            continue
        try:
            event = json.loads(data)
        except ValueError:
            if strict:
                raise
            continue
        if isinstance(event, dict):
            yield event
        elif strict:
            raise ValueError("invalid SSE event")


def _settlement(captured: bytes, tail: str | None, *, strict: bool = False) -> dict:
    raw = inflate_capture(captured)
    # A lossy decode can aid accounting but cannot prove a successful inference.
    text = raw.decode("utf-8", "strict" if strict else "replace")
    identities = set()
    terminal, error = False, False
    if text.lstrip().startswith("{"):
        try:
            message = json.loads(text)
        except ValueError:
            message = {}
        message = message if isinstance(message, dict) else {}
        events = (
            [{"type": "message_start", "message": message}]
            if message.get("type") == "message"
            else []
        )
        reason = message.get("stop_reason")
        terminal = bool(events and reason)
        if strict and (not isinstance(reason, str) or not reason.strip()):
            terminal = False
    else:
        # Compressed tails start mid-member; short plaintext captures repeat the head.
        if raw is captured and tail and not text.endswith(tail):
            if strict and len(captured) == _HEAD_BYTES:
                # A capped head can end mid-frame. Only its complete frames are evidence.
                text = text.replace("\r\n", "\n").rpartition("\n\n")[0]
            text += "\n\n" + tail
        events = _events(text, strict=strict)
    for event in events:
        kind = event.get("type")
        if strict and kind == "message_stop" and not identities:
            raise ValueError("terminal before message start")
        if kind == "message_start":
            message = event.get("message")
            identity = message.get("id") if isinstance(message, dict) else None
            if (
                isinstance(identity, str)
                and 0 < len(identity) <= 256
                and (not strict or identity.strip())
            ):
                identities.add(hashlib.sha256(identity.encode()).hexdigest())
            elif strict:
                raise ValueError("missing or invalid response identity")
        terminal = terminal or kind == "message_stop"
        error = error or kind == "error"
    return {
        "response_id_hash": next(iter(identities)) if len(identities) == 1 else None,
        "terminal_seen": terminal,
        "stream_error_seen": error,
    }


def _clean_transport(status: int | None, eof: bool | None, stream_error: bool | None) -> bool:
    return isinstance(status, int) and 200 <= status < 300 and eof is True and stream_error is False


def _normal_terminal(metadata: dict) -> bool:
    return bool(
        metadata["response_id_hash"]
        and metadata["terminal_seen"]
        and not metadata["stream_error_seen"]
    )


def is_normal_inference(
    *,
    status: int | None = None,
    captured: bytes | bytearray | None = None,
    tail: str | None = None,
    eof: bool | None = None,
    stream_error: bool | None = None,
) -> bool:
    """Check an already identified inference response without consulting or writing the ledger."""
    if (
        not _clean_transport(status, eof, stream_error)
        or not isinstance(captured, (bytes, bytearray))
        or not 0 < len(captured) <= _HEAD_BYTES
        or (tail is not None and (not isinstance(tail, str) or len(tail) > _TAIL_BYTES))
    ):
        return False
    try:
        return _normal_terminal(_settlement(bytes(captured), tail, strict=True))
    except (ValueError, RecursionError):  # Malformed evidence or excessively nested JSON.
        return False


_queue: queue.Queue | None = None
_writer: threading.Thread | None = None
_start_lock = threading.Lock()
# A write exception may follow a partial append: these rows are unconfirmed,
# not necessarily lost. Keep row counts separate from failed batch counts.
_stats = {
    "queued": 0,
    "written": 0,
    "dropped": 0,
    "write_errors": 0,
    "write_unconfirmed_rows": 0,
}


def parse_mode(raw: str | None) -> str:
    """``off`` unless the value is exactly ``observe``. Unknown values fail closed."""
    value = (raw or "").strip().lower()
    if value in ("", "off"):
        return "off"
    if value == "observe":
        return "observe"
    log.warning("THROTTLE_USAGE_LEDGER=%r is not off|observe; using off", raw)
    return "off"


def mode() -> str:
    return parse_mode(getattr(config, "USAGE_LEDGER_MODE", "off"))


def default_path() -> Path:
    return config._state_dir() / "usage-ledger.jsonl"


def _usage_from_message_obj(obj: dict) -> dict | None:
    usage = obj.get("usage") if isinstance(obj, dict) else None
    return usage if isinstance(usage, dict) else None


def parse_usage(captured: bytes, tail: str | None = None) -> tuple[dict | None, bool]:
    """Return ``(counts, complete)`` from one captured 2xx body. Never raises.

    ``counts`` has ``input``, ``output``, ``cacheRead``, ``cacheWrite`` or is
    ``None`` when no usage block was found. ``complete`` is True when a
    terminal ``message_delta`` (or a non-stream JSON body) was seen.
    """
    raw = inflate_capture(captured)
    if raw is not captured:
        # The tail is the last bytes of the COMPRESSED stream: not decodable on
        # its own, so the decoded head is the only evidence.
        tail = None
    text = raw.decode("utf-8", "replace")
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except ValueError:
            return None, False
        usage = _usage_from_message_obj(obj)
        if usage is None:
            return None, False
        return _counts(usage, usage.get("output_tokens")), True

    # Pick, never sum: message_start comes from the tail when the tail has one
    # (it cannot, but a stream that fits the head then has tail == head tail),
    # and the terminal message_delta comes from the tail when present. Taking
    # the last value makes an overlap between head and tail harmless.
    start, head_delta = _sse_events(text)
    tail_start, tail_delta = _sse_events(tail or "")
    if tail_start is not None:
        start = tail_start
    delta = tail_delta if tail_delta is not None else head_delta
    if start is None:
        return None, False
    output = delta if delta is not None else start.get("output_tokens")
    return _counts(start, output), delta is not None


def _sse_events(text: str) -> tuple[dict | None, int | None]:
    """``(message_start usage, last message_delta output_tokens)`` in one SSE text."""
    start: dict | None = None
    delta: int | None = None
    for event in _events(text):
        kind = event.get("type")
        if kind == "message_start":
            usage = _usage_from_message_obj(event.get("message") or {})
            if usage is not None:
                start = usage
        elif kind == "message_delta":
            usage = _usage_from_message_obj(event)
            if usage is not None and usage.get("output_tokens") is not None:
                delta = int(usage["output_tokens"] or 0)
    return start, delta


def _counts(usage: dict, output) -> dict:
    return {
        "input": int(usage.get("input_tokens") or 0),
        "output": int(output or 0),
        "cacheRead": int(usage.get("cache_read_input_tokens") or 0),
        "cacheWrite": int(usage.get("cache_creation_input_tokens") or 0),
    }


def attempt_capture_on() -> bool:
    raw = (getattr(config, "ATTEMPT_ID_CAPTURE_MODE", "off") or "").strip().lower()
    return mode() == "observe" and raw == "observe"


def _attempt_state(request) -> dict:
    state = request.get(ATTEMPT_KEY)
    if state is None:
        state = {"sends": 0, "responses": []}
        request[ATTEMPT_KEY] = state
    return state


def note_physical_attempt(request) -> None:
    """Count one upstream HTTP send for this gateway request. Never raises."""
    if not attempt_capture_on():
        return
    try:
        _attempt_state(request)["sends"] += 1
    except Exception:
        _stats["dropped"] += 1


def _provider_id(headers) -> str | None:
    found = {
        v
        for v in (headers.get("request-id"), headers.get("x-request-id"))
        if isinstance(v, str) and _PROVIDER_ID.fullmatch(v)
    }
    return found.pop() if len(found) == 1 else None  # two different ids: observe neither


def note_response(request, upstream) -> None:
    """Keep the provider request id of one upstream response (validated shape only)."""
    if not attempt_capture_on():
        return
    try:
        responses = _attempt_state(request)["responses"]
        if len(responses) < _MAX_RESPONSES:
            responses.append(_provider_id(upstream.headers))
    except Exception:
        _stats["dropped"] += 1


def _claim(request) -> tuple[str, str | None]:
    values = request.headers.getall(ATTEMPT_HEADER, [])
    if not values:
        return "missing", None
    if len(values) > 1:
        return ("repeated" if len(set(values)) == 1 else "conflicting"), None
    value = values[0]
    if not _UUID4.fullmatch(value):
        return "invalid", None
    with _seen_lock:
        if value in _seen_ids:
            _seen_ids.move_to_end(value)
            return "replayed", None
        _seen_ids[value] = None
        while len(_seen_ids) > _SEEN_MAX:
            _seen_ids.popitem(last=False)
    return "claimed", value


def correlation_of(request, via: str = "unknown") -> dict:
    """Row fields for this request's attempt correlation; ``{}`` when the capture is off."""
    if not attempt_capture_on():
        return {}
    try:
        binding, value = _claim(request)
        state = request.get(ATTEMPT_KEY) or {"sends": 0, "responses": []}
        sends, responses = int(state["sends"]), list(state["responses"])
        single = sends == 1 and len(responses) == 1 and via == "direct"
        return {
            "gateway_request_id": uuid.uuid4().hex,
            "attempt_binding": binding,
            "x_pi_attempt_id": value,
            "physical_attempts": sends,
            "upstream_responses": len(responses),
            "retry_observed": sends > 1,
            "provider_request_ids": responses,
            "provider_request_id": responses[0] if single else None,
        }
    except Exception:
        _stats["dropped"] += 1
        return {}


def record(
    *,
    bearer: str | None,
    model: str,
    project: str | None,
    status: int | None,
    captured: bytes | bytearray | None,
    seat: str | None = None,
    tail: str | None = None,
    now: float | None = None,
    session: str | None = None,
    eof: bool | None = None,
    stream_error: bool | None = None,
    via: str = "direct",
    elapsed_ms: int | None = None,
    correlation: dict | None = None,
) -> None:
    """Queue one row for this attempt. No-op when the ledger is off. Never raises."""
    if mode() == "off":
        return
    try:
        authoritative = via == "direct" and isinstance(bearer, str) and bearer not in {"", "_anon"}
        row: dict = {
            "epoch": int(time.time() if now is None else now),
            "bearer": bearer if authoritative else None,
            "account_authoritative": authoritative,
            "account_scope": "selected_upstream" if authoritative else "unknown_" + via,
            "model": model,
            "project": project or "_direct",
            "status": status,
        }
        if seat and seat != "-":  # seat_of answers "-" when the request named none
            row["seat"] = seat
        if session:
            row["session"] = session  # hashed session key (session_affinity.derive_key)
        if elapsed_ms is not None:
            row["elapsed_ms"] = max(0, int(elapsed_ms))
        if correlation:
            row.update(correlation)
        body = bytes(captured or b"")
        metadata = _settlement(body, tail)
        row.update(metadata, upstream_eof=eof)
        failed = bool(stream_error or metadata["stream_error_seen"] or (status and status >= 400))
        normal = _clean_transport(status, eof, stream_error) and _normal_terminal(metadata)
        row["settlement"] = "error" if failed else "normal" if normal else "unknown"
        # Aborted work can still consume quota. Parsed counts are observed lower
        # bounds, never a billing guarantee or proof of a useful native terminal.
        if captured and (metadata["response_id_hash"] or (status and 200 <= status < 300)):
            counts, complete = parse_usage(body, tail)
            if counts is not None:
                row.update(counts)
                row["usage_complete"] = complete
        _enqueue(row)
    except Exception:  # the ledger must never break a response
        _stats["dropped"] += 1
        log.debug("usage ledger record failed", exc_info=True)


def _enqueue(row: dict) -> None:
    global _queue, _writer
    with _start_lock:
        if _queue is None:
            _queue = queue.Queue(maxsize=_QUEUE_MAX)
            _writer = threading.Thread(target=_drain, name="usage-ledger", daemon=True)
            _writer.start()
    try:
        _queue.put_nowait(row)
        _stats["queued"] += 1
    except queue.Full:
        _stats["dropped"] += 1


def _drain() -> None:
    assert _queue is not None
    while True:
        batch = [_queue.get()]
        while len(batch) < _BATCH:
            try:
                batch.append(_queue.get_nowait())
            except queue.Empty:
                break
        try:
            write_rows(default_path(), batch)
            _stats["written"] += len(batch)
        except Exception:
            _stats["write_errors"] += 1
            _stats["write_unconfirmed_rows"] += len(batch)
            log.warning("usage ledger write failed; %d rows unconfirmed", len(batch), exc_info=True)


def write_rows(path: Path, rows: list[dict]) -> None:
    """Append rows as JSONL, rotating one generation when the cap is exceeded."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > MAX_BYTES:
        path.replace(path.with_name(path.name + ".1"))
    with path.open("a", encoding="utf-8") as fh:
        fh.write("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))


def stats() -> dict:
    return dict(_stats)


__all__ = [
    "MODES",
    "is_normal_inference",
    "mode",
    "parse_mode",
    "parse_usage",
    "record",
    "write_rows",
    "stats",
]
