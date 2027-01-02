"""MiniMax M4 Token Plan admission; no model calls or credential ownership.

Opt in on the dedicated existing gateway with THROTTLE_MINIMAX_PLAN=1.
FairBearerLimiter still owns queueing, pacing and single-flight revalidation.
This module owns only provider identity, response classification and the durable
quota/cooldown evidence that must not inherit Anthropic's reset clamps.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import tempfile
import time
import zlib
from collections.abc import Iterator, Mapping
from datetime import UTC
from email.utils import parsedate_to_datetime
from pathlib import Path

from aiohttp import web

from . import config, limiter

_PREFIX = "minimax:"
_TRANSIENT = {"1039", "2062"}
_TERMINAL = {"2056", "2067"}
_CODES = _TRANSIENT | _TERMINAL
_MAX_FILE_BYTES = 1024 * 1024
_MAX_SSE_LINE = 1024 * 1024
_SSE_EOL_RE = re.compile(rb"\r\n|\r|\n")
_MAX_ENTRIES = 1024
_POSITIVE_FRESH_S = 300.0
_FUTURE_SKEW_S = 5.0
# A quota wall is evidence, not a lock. Whatever reset epoch the meter or the
# provider supplies, one real request may revalidate the credential this often.
# A credit top-up invalidates a stale reset without any observation, and a
# 2056 probe costs no tokens, so the bound is deliberately short.
_TERMINAL_REPROBE_S = 60.0
_PROBE_LEASE = web.RequestKey("minimax.probe_lease", dict)
_ATTEMPT_STARTED = web.RequestKey("minimax.attempt_started", float)
_ATTEMPT_GENERATION = web.RequestKey("minimax.attempt_generation", str)
_CONFIRMED_SUCCESS = web.RequestKey("minimax.confirmed_success", bool)
_CAPTURE = web.RequestKey("minimax.response_capture", object)
_store: PlanState | None = None


def enabled() -> bool:
    return os.environ.get("THROTTLE_MINIMAX_PLAN") == "1"


def credential_fingerprint(key: str) -> str:
    """Domain-separated full digest; never persist or log the credential."""
    return hashlib.sha256(b"minimax\0" + key.encode("utf-8")).hexdigest()


def _values(headers: Mapping[str, str], name: str) -> list[str]:
    return [value for key, value in headers.items() if key.lower() == name]


def credential(headers: Mapping[str, str]) -> tuple[str | None, str | None]:
    """Resolve the exact credential sent; reject ambiguous/malformed headers."""
    auth = _values(headers, "authorization")
    api = _values(headers, "x-api-key")
    if len(auth) > 1 or len(api) > 1:
        return None, "duplicate credential headers"
    key = None
    if api:
        key = api[0].strip()
        if not key or key != api[0] or any(c.isspace() for c in key):
            return None, "invalid x-api-key header"
    if auth:
        parts = auth[0].split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None, "invalid Authorization header"
        bearer = parts[1]
        if key is not None and key != bearer:
            return None, "conflicting credential headers"
        key = bearer
    if key is None:
        return None, "missing MiniMax credential"
    return credential_fingerprint(key), None


def bearer_id(headers: Mapping[str, str]) -> str:
    fingerprint, error = credential(headers)
    return _PREFIX + fingerprint if fingerprint and error is None else "_anon"


def auth_refusal(headers: Mapping[str, str]) -> web.Response | None:
    if not enabled():
        return None
    _, error = credential(headers)
    if error is None:
        return None
    status = 401 if error.startswith("missing") else 400
    return web.json_response(
        {"type": "error", "error": {"type": "invalid_request_error", "message": error}},
        status=status,
        headers={"x-should-retry": "false"},
    )


def _closed_boundary(entry: Mapping[str, object]) -> float:
    """Earliest moment a closed credential may spend one real revalidation probe.

    ``reset_at`` is an estimate (a stale weekly meter, or a window a credit
    top-up invalidates), so it can only narrow the bounded probe cadence, never
    extend it. Entries persisted before this contract have no ``reprobe_at`` and
    fall back to ``blocked_at + _TERMINAL_REPROBE_S``.
    """
    blocked = float(entry["blocked_at"])
    candidates = [blocked + _TERMINAL_REPROBE_S]
    for key in ("reprobe_at", "reset_at"):
        value = _finite(entry.get(key))
        if value is not None:
            candidates.append(value)
    return min(candidates)


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def retry_after(headers: Mapping[str, str], now: float) -> float | None:
    """Valid delta/date wins, including zero; malformed values get local pacing."""
    raw = next((v for k, v in headers.items() if k.lower() == "retry-after"), None)
    if raw is None:
        return None
    try:
        value = float(raw)
        if math.isfinite(value) and value >= 0:
            return value
        return None
    except (TypeError, ValueError):
        return _http_date_retry_after(raw, now)


def _http_date_retry_after(raw: str, now: float) -> float | None:
    try:
        stamp = parsedate_to_datetime(raw)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        return max(0.0, stamp.timestamp() - now)
    except (TypeError, ValueError, OverflowError):
        return None


def _json_code(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    base = payload.get("base_resp")
    if isinstance(error, dict):
        code = str(error.get("code", ""))
        if code in _CODES:
            return code
        # Observed Anthropic-compatible MiniMax errors put the code in message.
        match = re.search(r"\((1039|2062|2056|2067)\)\s*$", str(error.get("message", "")))
        if match:
            return match.group(1)
    if isinstance(base, dict):
        code = str(base.get("status_code", ""))
        if code in _CODES:
            return code
    return None


def _decode_json(data: bytes) -> object:
    try:
        return json.loads(data)
    except (TypeError, ValueError):
        return None


def _sse_payloads(data: bytes) -> Iterator[object]:
    for line in data.splitlines():
        if line.startswith(b"data:"):
            yield _decode_json(line[5:].strip())


def response_code(body: bytes | bytearray | None) -> str | None:
    """Only error envelopes count; quoted numbers in generated text do not."""
    if not body:
        return None
    from .ratelimit import inflate_capture

    data = inflate_capture(bytes(body))
    code = _json_code(_decode_json(data))
    if code:
        return code
    for payload in _sse_payloads(data):
        code = _json_code(payload)
        if code:
            return code
    return None


def _successful_body(body: bytes | bytearray | None) -> bool:
    if not body:
        return False
    from .ratelimit import inflate_capture

    data = inflate_capture(bytes(body))
    payload = _decode_json(data)
    if payload is not None:
        return isinstance(payload, dict) and payload.get("type") == "message"
    return any(
        isinstance(payload, dict) and payload.get("type") == "message_stop"
        for payload in _sse_payloads(data)
    )


def terminal(meta: Mapping[str, str] | None) -> bool:
    return bool(meta and meta.get("minimax-error-code") in _TERMINAL)


def _read_json(path: Path) -> dict:
    with path.open("rb") as handle:
        raw = handle.read(_MAX_FILE_BYTES + 1)
    if len(raw) > _MAX_FILE_BYTES:
        raise ValueError("MiniMax state exceeds size bound")
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("MiniMax state is not an object")
    return result


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
        name = None
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if name is not None:
            with contextlib.suppress(OSError):
                os.unlink(name)


def _fingerprint(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


class PlanState:
    """One gateway's credential-scoped, restart-safe evidence; never a scheduler."""

    def __init__(self, path: Path, admission_path: Path | None = None) -> None:
        self.path = path
        self.admission_path = admission_path
        self.entries: dict[str, dict] = {}
        self.observations: dict[str, dict] = {}
        self.error: str | None = None
        self.observation_error: str | None = None
        self._write_lock = asyncio.Lock()
        self._registered: set[str] = set()
        self._dirty = False
        try:
            payload = _read_json(path)
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            self.error = "MiniMax persisted admission state is unreadable"
            return
        entries = payload.get("entries")
        if (
            payload.get("version") != 1
            or payload.get("provider") != "minimax"
            or not isinstance(entries, dict)
            or len(entries) > _MAX_ENTRIES
        ):
            self.error = "MiniMax persisted admission state has an invalid schema"
            return
        for fingerprint, entry in entries.items():
            if not self._valid_entry(fingerprint, entry):
                self.error = "MiniMax persisted admission state has an invalid entry"
                return
        self.entries = entries

    @staticmethod
    def _valid_entry(fingerprint: object, entry: object) -> bool:
        if not _fingerprint(fingerprint) or not isinstance(entry, dict):
            return False
        if entry.get("phase") not in {"closed", "cooldown", "probe"}:
            return False
        if entry.get("code") not in _CODES or _finite(entry.get("blocked_at")) is None:
            return False
        if not re.fullmatch(r"[0-9a-f]{32}", str(entry.get("generation", ""))):
            return False
        reset = entry.get("reset_at")
        if reset is not None and (_finite(reset) is None or reset <= entry["blocked_at"]):
            return False
        until = entry.get("until")
        if until is not None and _finite(until) is None:
            return False
        reprobe = entry.get("reprobe_at")
        if reprobe is not None and (_finite(reprobe) is None or reprobe <= entry["blocked_at"]):
            return False
        scope = "m4-weekly" if entry["code"] in _TERMINAL else "m4-rate"
        return entry.get("scope") == scope

    async def persist(self) -> None:
        async with self._write_lock:
            if not self._dirty:
                return
            # Snapshot only after taking the lock; a delayed old write cannot win.
            payload = {"version": 1, "provider": "minimax", "entries": dict(self.entries)}
            self._dirty = False
            try:
                await asyncio.to_thread(_write_json, self.path, payload)
            except (OSError, ValueError):
                self.error = "MiniMax admission state could not be persisted"
                self._dirty = True

    @staticmethod
    def _observation(fingerprint: object, value: object, now: float) -> dict | None:
        if not _fingerprint(fingerprint) or not isinstance(value, dict):
            return None
        if value.get("source") != "minimax-token-plan-remains":
            return None
        if type(value.get("base_status_code")) is not int or value["base_status_code"] != 0:
            return None
        observed = _finite(value.get("observed_at"))
        start = _finite(value.get("weekly_start_at"))
        reset = _finite(value.get("weekly_reset_at"))
        remaining = _finite(value.get("weekly_remaining_percent"))
        if None in (observed, start, reset, remaining):
            return None
        if not (0 < start <= observed < reset and observed <= now + _FUTURE_SKEW_S):
            return None
        if not 0 <= remaining <= 100:
            return None
        state = value.get("weekly_state")
        if state == "exhausted" and remaining != 0:
            return None
        if state == "allowed" and remaining <= 0:
            return None
        if state not in {"allowed", "exhausted"}:
            return None
        return value

    def _apply_observations(self, payload: dict, now: float) -> None:
        values = payload.get("entries")
        if (
            payload.get("version") != 1
            or payload.get("provider") != "minimax"
            or not isinstance(values, dict)
            or len(values) > _MAX_ENTRIES
        ):
            self.observation_error = "MiniMax observation has an invalid schema"
            return
        self.observation_error = None
        for fingerprint, raw in values.items():
            observation = self._observation(fingerprint, raw, now)
            if observation is None:
                self.observation_error = "MiniMax observation has an invalid entry"
                continue
            previous = self.observations.get(fingerprint)
            if previous and observation["observed_at"] < previous["observed_at"]:
                continue
            self.observations[fingerprint] = observation
            reset = observation["weekly_reset_at"]
            if reset <= now:
                continue
            entry = self.entries.get(fingerprint)
            if observation["weekly_state"] == "exhausted":
                if (
                    entry is None
                    or observation["observed_at"] > entry["blocked_at"]
                    or entry["code"] in _TRANSIENT
                ):
                    self.entries[fingerprint] = {
                        "phase": "closed",
                        "scope": "m4-weekly",
                        "code": "2056",
                        "blocked_at": observation["observed_at"],
                        "generation": secrets.token_hex(16),
                        "reset_at": reset,
                        "until": (entry or {}).get("until"),
                        "rate_code": (entry or {}).get("rate_code"),
                    }
                    self._registered.discard(fingerprint)
                    self._dirty = True
                elif (
                    entry.get("reset_at") is None
                    and observation["weekly_start_at"] <= entry["blocked_at"] < reset
                ):
                    self.entries[fingerprint] = {**entry, "reset_at": reset}
                    self._dirty = True
            elif entry is not None and observation["observed_at"] > entry["blocked_at"]:
                if (
                    now - observation["observed_at"] <= _POSITIVE_FRESH_S
                    and entry["phase"] == "closed"
                ):
                    self.entries[fingerprint] = {
                        **entry,
                        "phase": "probe",
                        "generation": secrets.token_hex(16),
                    }
                    self._registered.discard(fingerprint)
                    self._dirty = True

    async def refresh(self) -> None:
        if self.admission_path is not None:
            try:
                payload = await asyncio.to_thread(_read_json, self.admission_path)
            except FileNotFoundError:
                self.observation_error = "MiniMax observation is absent"
            except (OSError, ValueError):
                self.observation_error = "MiniMax observation is unreadable"
            else:
                self._apply_observations(payload, time.time())
        await self.persist()

    def advance(self, fingerprint: str, now: float) -> dict | None:
        entry = self.entries.get(fingerprint)
        if entry is None:
            return None
        if entry["phase"] == "closed":
            boundary = _closed_boundary(entry)
        elif entry["phase"] == "cooldown":
            boundary = entry.get("until")
        else:
            boundary = None
        if boundary is not None and now >= boundary:
            entry = {**entry, "phase": "probe", "generation": secrets.token_hex(16)}
            self.entries[fingerprint] = entry
            self._registered.discard(fingerprint)
            self._dirty = True
        if entry["phase"] == "probe" and fingerprint not in self._registered:
            limiter.require_retry_probe(_PREFIX + fingerprint, block_while_retry=True)
            self._registered.add(fingerprint)
        return entry

    async def note_response(
        self,
        fingerprint: str,
        code: str | None,
        headers: Mapping[str, str],
        *,
        status: int,
        started_at: float,
        confirmed: bool,
        probe_generation: str | None = None,
        owns_probe: bool = False,
    ) -> dict[str, str]:
        now = time.time()
        meta: dict[str, str] = {}
        persist_inline = True
        previous = self.entries.get(fingerprint)
        if code in _CODES:
            meta["minimax-error-code"] = code
            if code in _TERMINAL:
                observation = self.observations.get(fingerprint)
                reset = None
                if (
                    observation
                    and observation["weekly_start_at"] <= now < observation["weekly_reset_at"]
                ):
                    reset = observation["weekly_reset_at"]
                self.entries[fingerprint] = {
                    "phase": "closed",
                    "scope": "m4-weekly",
                    "code": code,
                    "blocked_at": now,
                    "generation": secrets.token_hex(16),
                    "reset_at": reset,
                    "reprobe_at": now + _TERMINAL_REPROBE_S,
                    "until": (previous or {}).get("until"),
                    "rate_code": (previous or {}).get("rate_code"),
                }
            else:
                delay = retry_after(headers, now)
                synthetic = delay is None
                if delay is None:
                    delay = min(60.0, max(1.0, config.CONCURRENCY_COOLDOWN_S))
                meta.update(
                    {
                        "retry-after": str(delay),
                        "minimax-retry-after": str(delay),
                        "minimax-synthetic-pause": str(synthetic).lower(),
                    }
                )
                until = max(now + delay, (previous or {}).get("until") or 0)
                # Short windows live in memory and in the limiter's async Retry-After
                # state. Awaiting a file+directory fsync here can outlast a short
                # cooldown itself and stall the retry it is pacing.
                persist_inline = until - now > config.MAX_HOLD_RETRY_AFTER_S
                # A later transient updates the shared rate window without erasing
                # terminal quota evidence or replacing its revalidation generation.
                if previous and previous["code"] in _TERMINAL:
                    self.entries[fingerprint] = {**previous, "until": until, "rate_code": code}
                else:
                    self.entries[fingerprint] = {
                        "phase": "cooldown",
                        "scope": "m4-rate",
                        "code": code,
                        "blocked_at": now,
                        "generation": secrets.token_hex(16),
                        "reset_at": None,
                        "until": until,
                        "rate_code": code,
                    }
                existing = config.bearer_limiters.get(_PREFIX + fingerprint)
                if existing is not None:
                    existing.note_retry_after(max(0.0, until - now))
                limiter.require_retry_probe(_PREFIX + fingerprint, block_while_retry=True)
            self._registered.discard(fingerprint)
            if persist_inline:
                self._dirty = True
        elif (
            confirmed
            and 200 <= status < 300
            and previous
            and previous["phase"] == "probe"
            and owns_probe
            and probe_generation == previous["generation"]
            and started_at >= previous["blocked_at"]
        ):
            # Only THIS generation's owned real-message probe may reopen. A
            # backdated meter or delayed earlier request cannot supply that proof.
            if (previous.get("until") or 0) > now:
                self.entries[fingerprint] = {
                    "phase": "cooldown",
                    "scope": "m4-rate",
                    "code": previous.get("rate_code") or "1039",
                    "blocked_at": now,
                    "generation": secrets.token_hex(16),
                    "reset_at": None,
                    "until": previous["until"],
                }
            else:
                self.entries.pop(fingerprint)
            self._registered.discard(fingerprint)
            self._dirty = True
        if persist_inline:
            await self.persist()
        return meta

    def refusal(self, fingerprint: str, now: float) -> web.Response | None:
        if self.error:
            return web.json_response(
                {"type": "error", "error": {"type": "api_error", "message": self.error}},
                status=503,
                headers={"x-should-retry": "false"},
            )
        entry = self.advance(fingerprint, now)
        if entry is None or entry["phase"] == "probe":
            return None
        if entry["phase"] == "cooldown":
            remaining = max(0.0, (entry.get("until") or now) - now)
            return _refusal(entry["code"], remaining, terminal=False)
        return _refusal(entry["code"], max(0.0, _closed_boundary(entry) - now), terminal=True)

    def snapshot(self) -> dict:
        return {
            "enabled": True,
            "state_error": self.error,
            "observation_error": self.observation_error,
            "credential_states": {key: dict(value) for key, value in self.entries.items()},
            "terminal_closed": any(value["phase"] == "closed" for value in self.entries.values()),
        }


def _refusal(code: str, delay: float | None, *, terminal: bool) -> web.Response:
    message = (
        "MiniMax Token Plan allowance is closed; the next bounded real probe revalidates it"
        if terminal
        else "MiniMax shared rate cooldown; retry after the indicated window"
    )
    headers = {"x-should-retry": "false" if terminal else "true", "x-throttle-minimax-code": code}
    if delay is not None:
        headers["retry-after"] = str(max(0, math.ceil(delay)))
    return web.json_response(
        {
            "type": "error",
            "error": {
                "type": "rate_limit_error",
                "message": f"{message} ({code})",
                "code": int(code),
            },
        },
        status=429,
        headers=headers,
    )


def initialize() -> PlanState | None:
    global _store
    if not enabled():
        return None
    if _store is None:
        raw = os.environ.get("THROTTLE_MINIMAX_STATE_FILE")
        base = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state")))
        path = Path(raw).expanduser() if raw else base / "throttler-gateway/minimax-plan-state.json"
        observation = os.environ.get("THROTTLE_MINIMAX_ADMISSION_FILE")
        _store = PlanState(path, Path(observation).expanduser() if observation else None)
    return _store


async def prepare(bid: str, lim=None) -> web.Response | None:
    if not enabled() or not bid.startswith(_PREFIX):
        return None
    current = initialize()
    await current.refresh()
    fingerprint = bid[len(_PREFIX) :]
    response = current.refusal(fingerprint, time.time())
    entry = current.entries.get(fingerprint)
    if lim is not None and entry and (entry.get("until") or 0) > time.time():
        if entry["phase"] == "cooldown":
            response = None  # The existing bounded fair queue waits out this cooldown.
        lim.note_retry_after(max(0.0, entry["until"] - time.time()))
        lim.require_retry_probe(block_while_retry=True)
    await current.persist()
    return response


def bind_probe_lease(request: web.Request, lease: dict[str, str]) -> None:
    if enabled():
        request[_PROBE_LEASE] = lease


def dispatch_refusal(request: web.Request, headers: Mapping[str, str]) -> web.Response | None:
    """Synchronous final check after ALL waits, immediately before transport."""
    if not enabled() or not _generation(request):
        return None
    failure = auth_refusal(headers)
    if failure is not None:
        return failure
    fingerprint, _ = credential(headers)
    current = initialize()
    response = current.refusal(fingerprint, time.time())
    if response is not None:
        return response
    bid = _PREFIX + fingerprint
    lim = config.bearer_limiters.get(bid)
    if lim is not None and lim.retry_after_remaining() > 0:
        return _refusal("1039", lim.retry_after_remaining(), terminal=False)
    lease = request.get(_PROBE_LEASE)
    if limiter.retry_probe_required(bid) and (lease is None or lease.get("bid") != bid):
        if lease is not None and limiter.try_begin_retry_probe(bid):
            lease["bid"] = bid
        else:
            return _refusal("1039", 1.0, terminal=False)
    entry = current.entries.get(fingerprint)
    request[_ATTEMPT_GENERATION] = entry["generation"] if entry else ""
    request[_ATTEMPT_STARTED] = time.time()
    request[_CONFIRMED_SUCCESS] = False
    return None


async def observe_response(
    request: web.Request,
    headers: Mapping[str, str],
    status: int,
    response_headers: Mapping[str, str],
    body: bytes | bytearray | None,
) -> tuple[int, dict[str, str]]:
    if not enabled() or not _generation(request):
        return status, {}
    fingerprint, error = credential(headers)
    if error or not fingerprint:
        return status, {}
    code = response_code(body)
    capture = request.get(_CAPTURE)
    observed = None
    if isinstance(capture, ResponseCapture):
        capture.flush()
        observed = capture.observed_code
    if code is None or (code in _TRANSIENT and observed in _TERMINAL):
        code = observed
    confirmed = 200 <= status < 300 and code is None and _successful_body(body)
    current = initialize()
    bid = _PREFIX + fingerprint
    lease = request.get(_PROBE_LEASE)
    owns_probe = bool(lease and lease.get("bid") == bid and limiter.retry_probe_inflight(bid))
    meta = await current.note_response(
        fingerprint,
        code,
        response_headers,
        status=status,
        started_at=request.get(_ATTEMPT_STARTED, 0.0),
        confirmed=confirmed,
        probe_generation=request.get(_ATTEMPT_GENERATION),
        owns_probe=owns_probe,
    )
    request[_CONFIRMED_SUCCESS] = confirmed
    return (429 if code in _CODES and 200 <= status < 300 else status), meta


def confirmed_success(request: web.Request) -> bool:
    return not enabled() or bool(request.get(_CONFIRMED_SUCCESS))


def can_finish_probe(bid: str) -> bool:
    if not enabled() or not bid.startswith(_PREFIX) or _store is None:
        return True
    return _store.error is None and bid[len(_PREFIX) :] not in _store.entries


def health() -> dict:
    if not enabled():
        return {"enabled": False}
    return _store.snapshot() if _store is not None else {"enabled": True, "initialized": False}


async def refresh() -> None:
    current = initialize()
    if current is not None:
        await current.refresh()


def queued_refusal(bid: str) -> web.Response | None:
    if not enabled() or not bid.startswith(_PREFIX) or _store is None:
        return None
    fingerprint = bid[len(_PREFIX) :]
    response = _store.refusal(fingerprint, time.time())
    entry = _store.entries.get(fingerprint)
    return response if _store.error or (entry and entry["phase"] == "closed") else None


class ResponseCapture:
    """Bounded decoded head/tail for error and completion evidence, never wire data."""

    def __init__(self, encoding: str = "", content_type: str = "text/event-stream") -> None:
        encoding = encoding.lower().strip()
        self.decoder = (
            zlib.decompressobj(31 if encoding == "gzip" else 15)
            if encoding in {"gzip", "deflate"}
            else None
        )
        self.head = bytearray()
        self.tail = bytearray()
        self.failed = False
        self.total = 0
        # Incremental SSE event scan (text/event-stream only) so a mid-stream
        # 2056 outside the 64 KiB head/tail window is still classified. Only
        # complete JSON data payloads count; assistant text never matches.
        self.content_type = content_type.lower()
        self._is_sse = "text/event-stream" in self.content_type
        self.observed_code: str | None = None
        self._sse_parts: list[bytes] = []  # unterminated physical line segments (no copy per feed)
        self._sse_parts_len = 0
        self._sse_event: list[bytes] = []
        self._sse_event_size = 0
        self._sse_event_drop = False
        self._dropping_sse_line = False
        self._carry_cr = False  # trailing CR at previous chunk end (CRLF boundary)
        self._flushed = False

    def _note_sse_code(self, code: str | None) -> None:
        if code in _CODES and (
            self.observed_code is None or self.observed_code not in _TERMINAL or code in _TERMINAL
        ):
            self.observed_code = code

    def _dispatch_sse_event(self) -> None:
        if self._sse_event and not self._sse_event_drop:
            joined = b"\n".join(self._sse_event)
            self._note_sse_code(_json_code(_decode_json(joined)))
        self._sse_event.clear()
        self._sse_event_size = 0
        self._sse_event_drop = False

    def _drop_sse_event(self) -> None:
        self._sse_event.clear()
        self._sse_event_size = 0
        self._sse_event_drop = True

    def _finish_sse_line(self, segment: bytes) -> None:
        if self._dropping_sse_line:
            self._dropping_sse_line = False
            self._drop_sse_event()
        else:
            if self._sse_parts:
                self._sse_parts.append(segment)
                raw = b"".join(self._sse_parts)
            else:
                raw = segment
            self._consume_sse_line(raw)
        self._sse_parts.clear()
        self._sse_parts_len = 0

    def _feed_sse_tail(self, tail: bytes) -> None:
        if self._dropping_sse_line:
            return
        self._sse_parts.append(tail)
        self._sse_parts_len += len(tail)
        if self._sse_parts_len > _MAX_SSE_LINE:
            self._sse_parts.clear()
            self._sse_parts_len = 0
            self._dropping_sse_line = True
            self._drop_sse_event()

    def _consume_sse_line(self, raw: bytes) -> None:
        if len(raw) > _MAX_SSE_LINE:
            self._drop_sse_event()
            return
        if not raw:
            self._dispatch_sse_event()
        elif raw.startswith(b"data:") and not self._sse_event_drop:
            payload = raw[5:].strip()
            size = self._sse_event_size + len(payload) + (1 if self._sse_event else 0)
            if size > _MAX_SSE_LINE:
                self._drop_sse_event()
            else:
                self._sse_event.append(payload)
                self._sse_event_size = size

    def _scan_sse(self, decoded: bytes) -> None:
        if not self._is_sse or self.observed_code in _TERMINAL or self._flushed or not decoded:
            return
        # O(1) append per newline-free chunk; segments are joined once at the line end.
        if not self._carry_cr and b"\r" not in decoded:
            lines = decoded.split(b"\n")
            for line in lines[:-1]:
                self._finish_sse_line(line)
                if self.observed_code in _TERMINAL:
                    return
            self._feed_sse_tail(lines[-1])
            return
        pos = 0
        if self._carry_cr:
            self._carry_cr = False
            if decoded[0:1] == b"\n":
                pos = 1
        for match in _SSE_EOL_RE.finditer(decoded, pos):
            start, end = match.span()
            if match.group() == b"\r" and end == len(decoded):
                self._carry_cr = True
            self._finish_sse_line(decoded[pos:start])
            pos = end
            if self.observed_code in _TERMINAL:
                return
        if pos < len(decoded):
            self._feed_sse_tail(decoded[pos:])

    def flush(self) -> None:
        """Evaluate a valid unterminated final data line/event at EOF (idempotent)."""
        if self._flushed:
            return
        self._flushed = True
        if self._is_sse and self.observed_code not in _TERMINAL and not self._dropping_sse_line:
            if self._sse_parts:
                self._consume_sse_line(b"".join(self._sse_parts))
            self._sse_parts.clear()
            self._sse_parts_len = 0
            self._dispatch_sse_event()
        self._sse_parts.clear()
        self._sse_parts_len = 0
        self._carry_cr = False

    def feed(self, chunk: bytes) -> None:
        if self.failed or self._flushed:
            return
        try:
            decoded = self.decoder.decompress(chunk, 16 * 1024 * 1024) if self.decoder else chunk
            if self.decoder and self.decoder.unconsumed_tail:
                self.failed = True
                return
        except zlib.error:
            self.failed = True
            return
        self._scan_sse(decoded)
        self.total += len(decoded)
        self.head.extend(decoded[: max(0, 65536 - len(self.head))])
        self.tail.extend(decoded[-65536:])
        del self.tail[: max(0, len(self.tail) - 65536)]

    def evidence(self) -> bytes:
        if self.failed:
            return b""
        if self.total <= 65536:
            return bytes(self.head)
        return bytes(self.head) + b"\n" + bytes(self.tail)


def start_capture(
    request: web.Request, *, encoding: str = "", content_type: str = "text/event-stream"
) -> None:
    if enabled():
        request[_CAPTURE] = ResponseCapture(encoding, content_type)


def capture_chunk(request: web.Request, chunk: bytes) -> None:
    capture = request.get(_CAPTURE)
    if capture is not None:
        capture.feed(chunk)


def captured_body(request: web.Request, fallback: bytes | bytearray) -> bytes | bytearray:
    capture = request.get(_CAPTURE)
    return capture.evidence() if capture is not None else fallback


def local_meta(response: web.Response) -> dict[str, str]:
    result = {"minimax-local-refusal": "true"}
    code = response.headers.get("x-throttle-minimax-code")
    if code:
        result["minimax-error-code"] = code
    return result


def _generation(request: web.Request) -> bool:
    return request.method == "POST" and request.path.rstrip("/").endswith(
        ("/v1/messages", "/v1/chat/completions")
    )
