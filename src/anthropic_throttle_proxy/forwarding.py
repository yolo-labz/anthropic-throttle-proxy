"""Upstream forwarding: target selection, central health polling, and the
single-attempt request/stream primitive.

These functions own the raw ``aiohttp.ClientSession`` hot path. No vendor AI
SDK is imported here (invariant #1).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from typing import TYPE_CHECKING

import aiohttp
from aiohttp import web

from . import account_pool, config, prospective_runtime, reserve_observer, usage_ledger
from . import minimax as _minimax
from .capability import record_loaded_module
from .config import log
from .metrics import M_CHAT_BODY_FITTED, M_CHAT_BODY_UNFITTABLE
from .pacing import _pace_dispatch
from .prospective_calibration import calibration_attempt
from .prospective_refusal import strip_incoming_provenance
from .ratelimit import (
    _bearer_id,
    _extract_ratelimit,
    _extract_zai_ratelimit_from_body,
    _parse_sse_usage,
)
from .routing import fit_chat_completions_body, lane_body_for_attempt, normalize_text_content_blocks

record_loaded_module(__file__)


def _prospective_reservation(request: web.Request, body: bytes | None, *, headers=None, url=None):
    """T003 reservation seam plumbing: generation attempts only.

    Returns the #297 bridge's ``runtime.reserve(selected, final_body)`` context
    for an actual generation attempt (POST carrying the final body), else the
    no-op context. Control GETs never enter the generation API; an enabled
    runtime decides whether a POST body is accountable. Owner, ledger
    and policy all live in ``prospective_runtime`` (#297); no parallel runtime.
    """
    if config.PROMOTIONAL_CREDIT_ONLY:
        from .credit_egress import owned_reservation

        owned = owned_reservation(
            prospective_runtime.get_runtime(request),
            prospective_runtime.get_selected_dispatch(request),
            method=request.method,
            url=url,
            headers=headers,
            body=body,
        )
        if owned is not None:
            return owned
    if request.method != "POST":
        return contextlib.nullcontext(None)
    return prospective_runtime.get_runtime(request).reserve(
        prospective_runtime.get_selected_dispatch(request), body
    )


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

# Result of a single forward attempt: (response, status, captured, exc, meta).
ForwardResult = tuple[
    "web.StreamResponse | None",
    "int | None",
    "bytearray | None",
    "Exception | None",
    "dict[str, str] | None",
]

_SUCCESS_HEADERS_CALLBACK_KEY = web.RequestKey(
    "anthropic_throttle_proxy.success_headers_callback", object
)


def set_success_headers_callback(request: web.Request, callback: Callable[[], None]) -> None:
    """Run ``callback`` once when this request receives upstream 2xx headers."""
    request[_SUCCESS_HEADERS_CALLBACK_KEY] = callback


def notify_success_headers(request: web.Request, status: int) -> None:
    if not 200 <= status < 300 or not _minimax.confirmed_success(request):
        return
    callback = request.pop(_SUCCESS_HEADERS_CALLBACK_KEY, None)
    if callable(callback):
        callback()


class RetryableStatusError(RuntimeError):
    """Upstream answered with a status the caller asked to treat as a failure.

    ``proxy_served`` is True when the response carried ``config.MARKER_HEADER``
    — a live central relayed an upstream 5xx — so the local tier must retry
    direct for this request but NOT mark central DOWN.
    """

    def __init__(self, message: str, proxy_served: bool = False) -> None:
        super().__init__(message)
        self.proxy_served = proxy_served


class StreamCommittedError(RuntimeError):
    """An upstream error AFTER the client response was already committed.

    ``_stream_response`` had already ``prepare()``'d + streamed part of the body
    (HTTP 200 + headers + chunks are on the wire) when the upstream stalled
    (sock_read) or errored mid-stream. The response cannot be retried —
    re-preparing would write a second response onto the committed connection
    → the client sees ``InvalidHTTPResponse`` (the recurring :8766 z.ai
    coding-endpoint failure, #130 deferred follow-up). The stream is
    ``write_eof``'d for a clean truncation instead, and this sentinel tells the
    caller to return the already-sent response WITHOUT retrying.
    """

    def __init__(self, cause: BaseException) -> None:
        super().__init__(f"upstream error after response committed: {cause!r}")
        self.__cause__ = cause


def is_central_response(upstream: aiohttp.ClientResponse) -> bool:
    """Only the configured central transport may endorse reserved refusal stamps."""
    return bool(
        config.CENTRAL_URL
        and str(getattr(upstream, "url", "")).startswith(config.CENTRAL_URL.rstrip("/") + "/")
        and upstream.headers.get(config.MARKER_HEADER) == "1"
    )


async def stamp_proxy_marker(_request: web.Request, response: web.StreamResponse) -> None:
    """``on_response_prepare`` hook: mark every response this proxy serves.

    Registered app-wide in ``proxy.main()`` so streamed relays, generated
    errors, and health responses all carry ``config.MARKER_HEADER``. See the
    constant's comment in config.py for why the local tier needs it.
    """
    response.headers[config.MARKER_HEADER] = "1"


def _target_url(base: str, path: str, query: str) -> str:
    url = f"{base}/{path}"
    return f"{url}?{query}" if query else url


def direct_target(path: str, query: str) -> tuple[str, aiohttp.ClientTimeout]:
    """Direct-upstream URL + timeout for this request, ignoring central."""
    timeout = aiohttp.ClientTimeout(
        total=None, sock_read=config.UPSTREAM_SOCK_READ_TIMEOUT, sock_connect=30
    )
    return _target_url(config.UPSTREAM, path, query), timeout


def pick_target(path: str, query: str) -> tuple[str, aiohttp.ClientTimeout, str]:
    """Choose upstream URL for this request.

    A configured central tier is preferred until it is explicitly marked down.
    Cold-starting as direct while the first health probe is still pending lets
    restart bursts bypass fleet-wide admission before central has a chance to
    answer, which recreates the rate-limit storm this proxy is meant to absorb.
    """
    if config.CENTRAL_URL and config.state["central_status"] != "down":
        client_timeout = aiohttp.ClientTimeout(
            total=None,
            sock_read=config.CENTRAL_SOCK_READ_TIMEOUT,
            sock_connect=config.CENTRAL_FORWARD_TIMEOUT,
        )
        return _target_url(config.CENTRAL_URL, path, query), client_timeout, "central"
    url, client_timeout = direct_target(path, query)
    return url, client_timeout, "direct"


def _record_central_sample(healthy: bool, detail: str = "") -> None:
    """Fold one probe result into the hysteresis counters and flip status only
    once a consecutive-sample threshold is crossed.

    A single transient miss no longer abandons central (which would flip the
    whole local fleet to direct fallback); it takes ``CENTRAL_HEALTH_FAIL_THRESHOLD``
    consecutive failures to go DOWN and ``CENTRAL_HEALTH_OK_THRESHOLD`` consecutive
    successes to go UP. Logs only on an actual transition so steady state is quiet.
    """
    st = config.state
    if healthy:
        st["central_consecutive_ok"] = int(st.get("central_consecutive_ok", 0)) + 1
        st["central_consecutive_fail"] = 0
        if st["central_status"] == "up":
            return
        # Cold start ("unknown") adopts central on the FIRST healthy probe. There is
        # no established relationship to protect, and defaulting to direct upstream
        # during startup/restart recreates the unqueued-upstream firehose this
        # hysteresis exists to prevent (Codex review, PR #35). The OK_THRESHOLD
        # re-adoption delay applies ONLY when recovering from a DOWN — there we
        # don't trust a flapping central immediately.
        ok_needed = config.CENTRAL_HEALTH_OK_THRESHOLD if st["central_status"] == "down" else 1
        if st["central_consecutive_ok"] >= ok_needed:
            log(f"central {config.CENTRAL_URL} is UP (after {st['central_consecutive_ok']} ok)")
            st["central_status"] = "up"
    else:
        st["central_consecutive_fail"] = int(st.get("central_consecutive_fail", 0)) + 1
        st["central_consecutive_ok"] = 0
        if (
            st["central_status"] != "down"
            and st["central_consecutive_fail"] >= config.CENTRAL_HEALTH_FAIL_THRESHOLD
        ):
            log(f"central DOWN: {detail} (after {st['central_consecutive_fail']} fails)")
            st["central_status"] = "down"


async def _poll_central_once(session: aiohttp.ClientSession) -> None:
    """One central health probe; fold the result into the hysteresis counters.

    Never raises — a failed probe is recorded as an unhealthy sample.
    """
    try:
        async with session.get(config.CENTRAL_URL + config.CENTRAL_HEALTH_PATH) as r:
            try:
                payload = await r.json(content_type=None)
            except Exception:
                payload = {}
            upstream_egress_ok = payload.get("upstream_egress_ok", True)
            if r.status == 200 and upstream_egress_ok:
                _record_central_sample(True)
            else:
                detail = payload.get("upstream_egress_error") or f"health returned {r.status}"
                _record_central_sample(False, str(detail))
    except Exception as exc:
        _record_central_sample(False, f"unreachable: {exc!r}")


async def central_health_loop() -> None:
    """Background poll of central /__throttle/health. Updates state."""
    if not config.CENTRAL_URL:
        return
    timeout = aiohttp.ClientTimeout(total=config.CENTRAL_HEALTH_TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        while True:
            await _poll_central_once(session)
            config.state["central_last_check"] = time.time()
            await asyncio.sleep(config.CENTRAL_HEALTH_INTERVAL)


def proxy_owns_key() -> bool:
    """True when THIS instance injects its own credential upstream.

    On such a lane (Kimi :8767) a 401/403 is the lane's own key being dead. On
    the client-provides-key Anthropic lane the same status means one client's
    OAuth token went stale, which is a per-request event and must never be
    published as a lane-level verdict.
    """
    return config.API_KEY_ROUTING_MODE in {"overflow", "prefer"} and bool(config.API_KEY_FILE)


# A lane can be dead for billing rather than authentication, and the two look
# nothing alike on the wire. Moonshot answers a suspended account with **429**
# and "is suspended due to insufficient balance, please recharge" (measured
# 04/08/2026); z.ai answered an exhausted plan with 402. Treating every 429 as
# a dead key would close a lane that is merely rate-limited, so the verdict
# needs the body, not just the status.
_BILLING_DEAD_MARKERS = (
    "suspended",
    "insufficient balance",
    "insufficient_quota",
    "insufficient quota",
    "recharge",
    "billing",
    "payment required",
)


def _clip(message: str, limit: int = 400) -> str:
    """Cut a vendor error on a WORD boundary.

    Mid-word truncation reads as a rendering bug rather than as the message it
    is — 04/08/2026 the Kimi row ended at "please recharge your account or
    check your".
    """
    message = " ".join(message.split())
    if len(message) <= limit:
        return message
    return f"{message[:limit].rsplit(' ', 1)[0]}…"


def _lane_credential_dead(status: int, text: str) -> bool:
    """True when the status+body says this lane cannot serve until a human acts."""
    if status in (401, 403, 402):
        return True
    if status == 429:
        lowered = text.lower()
        return any(marker in lowered for marker in _BILLING_DEAD_MARKERS)
    return False


def note_upstream_auth(status: int, body: bytes | None = None) -> None:
    """Record whether the upstream still serves this lane's own credential.

    No-op unless this proxy owns the key. A rejected credential (401/403), a
    payment-required (402), or a 429 whose body names a suspension/balance
    problem closes the lane; any 2xx reopens it, so a recharged key recovers on
    the first successful request with no restart and no probe.
    """
    if not proxy_owns_key():
        return
    text = ""
    if body:
        text = bytes(body[:4096]).decode("utf-8", "replace")
    if _lane_credential_dead(status, text):
        detail = ""
        with contextlib.suppress(Exception):
            payload = json.loads(text)
            detail = _clip(str((payload.get("error") or {}).get("message") or ""))
        if config.state["upstream_auth_ok"]:
            log(f"upstream-auth-rejected status={status} detail={detail!r}")
        config.state["upstream_auth_ok"] = False
        config.state["upstream_auth_error"] = detail or f"upstream returned {status}"
        config.state["upstream_auth_last_check"] = time.time()
    elif 200 <= status < 300:
        if not config.state["upstream_auth_ok"]:
            log("upstream-auth-recovered")
        config.state["upstream_auth_ok"] = True
        config.state["upstream_auth_error"] = ""
        config.state["upstream_auth_last_check"] = time.time()


_LEDGER_TAIL_BYTES = 64 * 1024


def capture_response_chunk(
    request: web.Request, captured: bytearray, chunk: bytes, cap_limit: int
) -> None:
    """Capture provider evidence and the bounded transport prefix once per chunk."""
    _minimax.capture_chunk(request, chunk)
    if len(captured) < cap_limit:
        captured.extend(chunk[: cap_limit - len(captured)])


async def _stream_response(
    request: web.Request,
    upstream: aiohttp.ClientResponse,
    *,
    headers: Mapping[str, str] | None = None,
) -> ForwardResult:
    """Stream an open upstream response back to the client, capturing usage.

    Tees up to 1 MiB of the body into a buffer so the caller can scan the SSE
    ``usage`` block after the client finishes reading — the usage block lives
    in the final few KB of any claude response, even for long generations.
    """
    provider_headers = request.headers if headers is None else headers
    drop_headers = config.HOP_HEADERS
    if not is_central_response(upstream):
        # on_prepare marks every relay, so an upstream marker/body is not
        # provenance. Strip reserved verdicts before our own marker is added.
        drop_headers = config.HOP_HEADERS | {
            "x-throttle-admission-closed",
            config.QUEUE_TIMEOUT_HEADER,
            config.PACING_HEADER,
            config.ENTITLEMENT_REFUSAL_HEADER,
        }
    resp_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in drop_headers}
    if prospective_runtime.get_runtime(request).mode != "off":
        # Enabled strict supports direct transport only. No upstream header,
        # including a proxy marker, grants local prospective provenance.
        resp_headers = strip_incoming_provenance(resp_headers)
    meta = _extract_ratelimit(upstream.headers)
    # Status only: reading the body here would drain the stream the client is
    # about to receive. The lane verdict needs the status; the human-readable
    # detail is attached on the paths that have already buffered the body.
    note_upstream_auth(upstream.status)
    if upstream.status in config.THROTTLE_STATUSES or (
        _minimax.enabled() and upstream.content_type == "application/json"
    ):
        body = await upstream.read()
        meta.update(
            _extract_zai_ratelimit_from_body(
                body,
                quota_jitter_s=config.ZAI_QUOTA_RESET_JITTER_S,
            )
        )
        status, provider_meta = await _minimax.observe_response(
            request, provider_headers, upstream.status, upstream.headers, body
        )
        meta.update(provider_meta)
        if _minimax.terminal(meta):
            resp_headers["x-should-retry"] = "false"
        notify_success_headers(request, status)
        captured = bytearray(body[: 1024 * 1024])
        return (
            web.Response(status=status, headers=resp_headers, body=body),
            status,
            captured,
            None,
            meta,
        )
    notify_success_headers(request, upstream.status)
    response = web.StreamResponse(status=upstream.status, headers=resp_headers)
    _minimax.start_capture(
        request,
        encoding=upstream.headers.get("Content-Encoding", ""),
        content_type=upstream.headers.get("Content-Type", ""),
    )
    await response.prepare(request)
    captured = bytearray()
    cap_limit = 1024 * 1024
    # Usage ledger only (off by default): keep the LAST bytes too, because the
    # terminal message_delta carries the final output count and a long stream
    # overflows the head capture above. Bounded; no I/O here.
    ledger_on = config.USAGE_LEDGER_MODE != "off"
    tail = bytearray()
    total = 0
    stream_error = True
    try:
        async for chunk in upstream.content.iter_any():
            if not chunk:
                break
            capture_response_chunk(request, captured, chunk, cap_limit)
            if ledger_on:
                total += len(chunk)
                tail.extend(chunk[-_LEDGER_TAIL_BYTES:])
                del tail[: max(0, len(tail) - _LEDGER_TAIL_BYTES)]
            await response.write(chunk)
        stream_error = False
    except Exception as mid_exc:
        # Upstream stalled/errored AFTER 200 + headers + partial body are on the
        # wire. End the stream cleanly (write_eof → the client sees a valid
        # truncated HTTP response it can detect+retry, NOT InvalidHTTPResponse)
        # and signal via StreamCommittedError that the response is committed —
        # the caller must NOT retry (re-preparing writes a second response on
        # this connection → corruption). #130 deferred follow-up.
        with contextlib.suppress(Exception):
            await response.write_eof()
        return response, upstream.status, captured, StreamCommittedError(mid_exc), meta
    finally:
        if ledger_on:
            usage_ledger.save_capture(request, upstream, captured, tail, stream_error)
    if ledger_on:
        meta["usage_tail"] = tail.decode("utf-8", "replace")
        meta["usage_stream_bytes"] = str(total)
    status, provider_meta = await _minimax.observe_response(
        request,
        provider_headers,
        upstream.status,
        upstream.headers,
        _minimax.captured_body(request, captured),
    )
    meta.update(provider_meta)
    notify_success_headers(request, status)
    await response.write_eof()
    return response, status, captured, None, meta


def _rebind_headers(headers: Mapping[str, str], body_length: int) -> dict[str, str]:
    """Replace Content-Length after a body-shaping transform rewrote the body.

    The rebinding REQUIRES a plain mapping: ``proxy.handler`` builds one from a
    dict comprehension over ``request.headers.items()`` (duplicates already
    collapsed upstream of here), so this comprehension cannot silently drop a
    distinct duplicate value. A multi-dict would collapse duplicates here
    (last-wins) — fail loudly instead of letting that premise rot (issue #238
    follow-up 3).
    """
    assert isinstance(headers, dict), "header rebinding needs the plain dict proxy.handler builds"
    out = {k: v for k, v in headers.items() if k.lower() != "content-length"}
    out["Content-Length"] = str(body_length)
    return out


def reconcile_attempt_body(
    request: web.Request, body: bytes | None, headers: Mapping[str, str]
) -> tuple[bytes | None, dict[str, str]]:
    """Resolve the per-attempt body shape against the credential actually sent.

    The Claude Code identity block is an OAuth entitlement requirement and a
    BILLING reclassification for a metered ``x-api-key`` attempt: measured
    09/11/2026 on the proton Ultra account, the byte-identical request returns
    200 without the marker and ``400 "Your credit balance is too low"`` with it
    while the org holds $200 of API credits. The router can switch credentials
    between attempts, so BOTH transports — this direct one and the SSE
    keepalive-hold, which builds its own request — resolve it here instead of
    once per request. Streaming is the common case for a pane, so a hold that
    skipped this reconciliation failed where the same non-streaming body
    succeeded.
    """
    plain = headers if isinstance(headers, dict) else dict(headers)
    if request.method != "POST" or body is None:
        return body, plain
    reconciled = lane_body_for_attempt(request, body, plain)
    if config.PROMOTIONAL_CREDIT_ONLY and reconciled is not None:
        runtime = prospective_runtime.get_runtime(request)
        selected = prospective_runtime.get_selected_dispatch(request)
        payload = runtime.pi_fable_payload(selected, reconciled)
        if payload is not None and "service_tier" not in payload:
            payload["service_tier"] = "standard_only"
            reconciled = json.dumps(payload, separators=(",", ":")).encode()
    if reconciled is None or reconciled == body:
        return body, plain
    return reconciled, _rebind_headers(plain, len(reconciled))


async def _forward_once(
    request: web.Request,
    headers: Mapping[str, str],
    body: bytes | None,
    url: str,
    client_timeout: aiohttp.ClientTimeout,
    retryable_statuses: set[int] | None = None,
) -> ForwardResult:
    """Forward request to URL and stream the response back.

    Distinguishes client-side disconnects from upstream errors so the caller
    can retry upstream failures but not waste cycles retrying after the client
    gave up. Returns ``(response, status, captured, None, meta)`` on success or
    ``(None, None, None, exc, None)`` on upstream failure, where ``meta`` is the
    extracted upstream rate-limit headers. Raises ConnectionResetError /
    ClientConnectionResetError on client-side disconnect.
    """
    if request.method == "POST" and prospective_runtime.get_runtime(request).mode != "off":
        headers = strip_incoming_provenance(headers)
    body, headers = reconcile_attempt_body(request, body, headers)
    # Per-attempt target identity: central receives the original body, while a
    # direct Z.AI retry gets the same shaping as an initial direct request. Both
    # transforms are no-ops off the Z.AI coding endpoint, which is why they can
    # be chained here without a per-caller guard.
    if request.method == "POST" and body is not None:
        normalized = normalize_text_content_blocks(body, url)
        fitted, fit_meta = fit_chat_completions_body(normalized, url)
        if fit_meta.get("fitted"):
            # Clipping a model's history is not silent: the operator can see it.
            M_CHAT_BODY_FITTED.inc()
            log(
                f"chat_body_fit path={request.path} normalized={len(normalized)} "
                f"final={len(fitted)} turns_dropped={fit_meta['turns_dropped']}"
            )
        elif fit_meta.get("reason") == "unfittable":
            # The 413 this exists to prevent is still coming. Count it, or the
            # next hunt starts blind and the fitted counter reads green.
            M_CHAT_BODY_UNFITTABLE.inc()
            log(f"chat_body_unfittable path={request.path} normalized={len(normalized)}")
        if fitted != body:
            body = fitted
            headers = _rebind_headers(headers, len(body))
    connector = aiohttp.TCPConnector(ssl=True)
    async with aiohttp.ClientSession(
        timeout=client_timeout,
        connector=connector,
        auto_decompress=False,
    ) as session:
        # Burst-smoothing pace (no-op when THROTTLE_MIN_DISPATCH_GAP_MS=0).
        # Placed inside the session context so the connector + TLS handshake
        # set-up time doesn't count against the gap budget — we pace the
        # actual upstream request issuance, not the prep.
        await _pace_dispatch()
        # T003 final-body reservation seam: the LAST admission point — after
        # normalize/fit/rebind and after pacing, immediately before transport
        # handoff. One reserve per actual attempt, so the caller's retries can
        # never double-debit. permit.handoff() is synchronous and is the last
        # statement before session.request (no intervening await): unsent
        # cancellation rolls back inside the bridge while sent/unknown outcomes
        # keep the debt. LocalProspectiveRefusal propagates untouched — the
        # caller catches it OUTSIDE, before provider retry/AIMD handling — and
        # transport exceptions below are never translated into local policy.
        async with _prospective_reservation(request, body, headers=headers, url=url) as permit:
            with calibration_attempt(permit) as calibration:
                refusal = _minimax.dispatch_refusal(request, headers)
                if refusal is not None:
                    return (
                        refusal,
                        refusal.status,
                        bytearray(refusal.body),
                        None,
                        _minimax.local_meta(refusal),
                    )
                if permit is not None:
                    permit.handoff()
                pool_ticket = None
                if (
                    config.ACCOUNT_ROUTING_MODE == "round_robin"
                    and request.method == "POST"
                    and request.path.rstrip("/") in {"/v1/messages", "/v1/chat/completions"}
                    and url.startswith(config.UPSTREAM.rstrip("/") + "/")
                ):
                    pool_ticket = account_pool.BALANCER.begin(_bearer_id(headers))
                pool_usage = None
                try:
                    reserve_observer.observe(request, headers)
                    usage_ledger.note_physical_attempt(request)
                    async with session.request(
                        request.method,
                        url,
                        headers=headers,
                        data=body,
                        allow_redirects=False,
                    ) as upstream:
                        usage_ledger.note_response(request, upstream)
                        if retryable_statuses and upstream.status in retryable_statuses:
                            payload = await upstream.read()
                            pool_usage = _parse_sse_usage(payload)
                            calibration.response(
                                payload[: 1024 * 1024],
                                upstream.status,
                                upstream.headers,
                                request.path,
                            )
                            return (
                                None,
                                upstream.status,
                                bytearray(payload[: 1024 * 1024]),
                                RetryableStatusError(
                                    f"retryable upstream status {upstream.status}",
                                    proxy_served=is_central_response(upstream),
                                ),
                                _extract_ratelimit(upstream.headers),
                            )
                        if _minimax.enabled():
                            result = await _stream_response(request, upstream, headers=headers)
                        else:
                            result = await _stream_response(request, upstream)
                        record_credit = getattr(permit, "record_credit_response", None)
                        if record_credit is not None:
                            await record_credit(upstream, result[2], result[3])
                        pool_usage = _parse_sse_usage(bytes(result[2])) if result[2] else None
                        calibration.response(
                            result[2], upstream.status, upstream.headers, request.path, result[3]
                        )
                        return result
                except aiohttp.ClientConnectionResetError:
                    # Keep client disconnects distinct from retryable upstream errors.
                    raise
                except (TimeoutError, aiohttp.ClientError) as exc:
                    calibration.transport_error()
                    return None, None, None, exc, None
                finally:
                    account_pool.BALANCER.finish(pool_ticket, pool_usage)
