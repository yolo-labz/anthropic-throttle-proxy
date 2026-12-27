"""Pure parsers for upstream rate-limit headers, SSE usage, and request identity.

Everything here is side-effect-light: header → dict, body → model string, SSE
buffer → token counts, and the anonymized bearer/client identifiers used to key
the per-bearer limiters. The reactive ``_apply_unified`` (which reads the
monkeypatchable ``UTILIZATION_TARGET``) lives in :mod:`proxy`, not here, so the
test-suite can patch it on the ``proxy`` namespace.
"""

from __future__ import annotations

import contextlib
import hashlib
import json as _json
import math
import re
import time
import zlib
from datetime import datetime
from typing import TYPE_CHECKING

from .metrics import M_RATELIMIT_REQUESTS_REMAINING, M_RATELIMIT_TOKENS_REMAINING

if TYPE_CHECKING:
    from collections.abc import Mapping

    from aiohttp import web


API_KEY_BEARER_ID = "api-key"
_API_KEY_BEARER_ID = API_KEY_BEARER_ID  # legacy private alias


def _api_key_id(_value: str) -> str:
    """Stable non-secret limiter key for the single configured API-key bearer."""
    return _API_KEY_BEARER_ID


def _bearer_id(headers: Mapping[str, str]) -> str:
    """Anonymized 8-hex bearer identifier. Keys per-bearer semaphores.

    Claude Code sends Authorization: Bearer <oauth-token>. Hashing the FULL
    header (including 'Bearer ' prefix) is fine — different bearers → different
    digests. Anonymous tag, never logs or exposes the token itself.

    Returns '_anon' when no auth header (health checks, /metrics, etc) so
    those requests share a single bypass slot rather than minting one slot
    per random caller.
    """
    from . import minimax, vertex

    if minimax.enabled():
        return minimax.bearer_id(headers)
    if vertex.enabled():
        return vertex.bearer_id(headers)
    auth = headers.get("Authorization") or headers.get("authorization")
    if not auth:
        api_key = headers.get("x-api-key") or headers.get("X-Api-Key") or headers.get("X-API-Key")
        if api_key:
            return _api_key_id(api_key)
    if not auth:
        return "_anon"
    return hashlib.sha256(auth.encode("utf-8", "replace")).hexdigest()[:8]


def _client_id(request: web.Request) -> str:
    """Identify the originating client connection for fair-queueing.

    Priority:
    1. X-Throttle-Client-Id header (explicit override).
    2. (peer_host, peer_port) tuple — unique per TCP connection on localhost.
    3. "_unknown" fallback.

    A claude-TUI keeps a keep-alive TCP, so its peer port stays stable for the
    session — exactly the discriminator the fair limiter needs. One PID with
    multiple TCPs still gets fair-shared across those TCPs, strictly better
    than the previous all-or-nothing behaviour.
    """
    cid = request.headers.get("X-Throttle-Client-Id")
    if cid:
        return cid
    peer = None
    try:
        peer = request.transport.get_extra_info("peername") if request.transport else None
    except Exception:
        peer = None
    if peer:
        return f"{peer[0]}:{peer[1]}"
    return "_unknown"


# Upstream rate-limit headers we surface for proactive pacing + diagnosis.
# Two families, depending on the auth regime:
#   API-key (pay-as-you-go): anthropic-ratelimit-{requests,tokens,...}-* with
#     remaining counts + RFC-3339 *-reset; retry-after (int seconds) on 429.
#   OAuth (Claude Code Max/Pro): anthropic-ratelimit-unified-* exposing 5h/7d
#     window UTILIZATION (0..1) + status (allowed/rejected) + epoch reset.
#     Measured 21/05/2026 against a Max-20x token — the OAuth family does NOT
#     include the remaining-count headers above, so utilization is the signal.
_RATELIMIT_HEADER_KEYS = (
    "retry-after",
    "anthropic-ratelimit-requests-limit",
    "anthropic-ratelimit-requests-remaining",
    "anthropic-ratelimit-requests-reset",
    "anthropic-ratelimit-tokens-limit",
    "anthropic-ratelimit-tokens-remaining",
    "anthropic-ratelimit-tokens-reset",
    "anthropic-ratelimit-input-tokens-remaining",
    "anthropic-ratelimit-input-tokens-reset",
    "anthropic-ratelimit-output-tokens-remaining",
    "anthropic-ratelimit-output-tokens-reset",
    # OAuth unified-window family.
    "anthropic-ratelimit-unified-status",
    "anthropic-ratelimit-unified-reset",
    "anthropic-ratelimit-unified-representative-claim",
    "anthropic-ratelimit-unified-5h-status",
    "anthropic-ratelimit-unified-5h-utilization",
    "anthropic-ratelimit-unified-5h-reset",
    "anthropic-ratelimit-unified-7d-status",
    "anthropic-ratelimit-unified-7d-utilization",
    "anthropic-ratelimit-unified-7d-reset",
    "anthropic-ratelimit-unified-7d_oi-status",
    "anthropic-ratelimit-unified-7d_oi-utilization",
    "anthropic-ratelimit-unified-7d_oi-reset",
)

_ZAI_QUOTA_CODES = {"1308", "1316", "1317"}
# Z.AI's concurrency refusal ("Rate limit reached for requests"), measured 04/12/2026
# as every 429 on :8766 during the 00:13–00:53 BRT fleet burst. Width, not quota.
ZAI_CONCURRENCY_CODE = "1302"


def _is_zai_concurrency_refusal(meta: Mapping[str, str] | None) -> bool:
    """True when a z.ai 429 is the provider's explicit concurrency code (1302)."""
    return bool(meta) and meta.get("zai-error-code") == ZAI_CONCURRENCY_CODE


def _extract_ratelimit(headers: Mapping[str, str]) -> dict[str, str]:
    """Pull the subset of rate-limit headers we care about into a plain dict.

    Case-insensitive (aiohttp's CIMultiDict handles that). Returns only the
    keys that were actually present, so an empty dict means "upstream sent no
    rate-limit headers" — the key signal for the OAuth-vs-API-key question.
    """
    out = {}
    for key in _RATELIMIT_HEADER_KEYS:
        val = headers.get(key)
        if val is not None:
            out[key] = val
    return out


def _parse_retry_after(meta: Mapping[str, str] | None) -> float:
    """Seconds from a Retry-After header (integer form). 0.0 if absent/unparseable.

    Anthropic uses integer-seconds Retry-After; the HTTP-date form is not
    emitted by the Messages API, so we don't parse it.
    """
    raw = meta.get("retry-after") if meta else None
    if raw is None:
        return 0.0
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 0.0


def _first_json_key(value: object, keys: set[str]) -> object | None:
    """Return the first value matching any key in a nested JSON object."""
    if isinstance(value, dict):
        for key, child in value.items():
            if key in keys:
                return child
            found = _first_json_key(child, keys)
            if found is not None:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _first_json_key(child, keys)
            if found is not None:
                return found
    return None


def _parse_zai_reset_epoch(raw: object) -> float | None:
    """Parse z.ai reset_time/resetAt values into epoch seconds.

    Numeric values are seconds or milliseconds since epoch. Naive datetime
    strings are treated as Beijing wall clock because z.ai's Coding Plan error
    bodies omit a timezone while the associated log IDs use UTC+08.
    """
    if raw is None:
        return None
    if isinstance(raw, int | float):
        value = float(raw)
        return value / 1000.0 if value > 1_000_000_000_000 else value
    text = str(raw).strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        value = None
    if value is not None:
        return value / 1000.0 if value > 1_000_000_000_000 else value
    normalized = text.replace(" ", "T")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    if not re.search(r"[+-]\d{2}:?\d{2}$", normalized):
        normalized += "+08:00"
    try:
        return datetime.fromisoformat(normalized).timestamp()
    except ValueError:
        return None


def _extract_zai_ratelimit_from_body(
    body: bytes | None,
    *,
    now: float | None = None,
    quota_jitter_s: float = 0.0,
) -> dict[str, str]:
    """Extract z.ai Coding Plan 429 details from a JSON response body.

    z.ai emits no Retry-After header for plan quota exhaustion. The reset is in
    the JSON body (`reset_time`, variants, or the older message text). We map
    that to the same metadata key the rest of the proxy already honors.
    """
    if not body:
        return {}
    try:
        payload = _json.loads(body)
    except (TypeError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}

    code_raw = _first_json_key(payload, {"code"})
    code = str(code_raw) if code_raw is not None else ""
    out: dict[str, str] = {}
    if code:
        out["zai-error-code"] = code

    reset_raw = _first_json_key(
        payload,
        {"reset_time", "resetTime", "reset_at", "resetAt", "resume_at", "resumeAt"},
    )
    reset_epoch = _parse_zai_reset_epoch(reset_raw)
    if reset_epoch is None:
        message = str(_first_json_key(payload, {"message"}) or "")
        match = re.search(r"reset at (\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})", message, re.I)
        if match:
            reset_epoch = _parse_zai_reset_epoch(match.group(1))

    if code in _ZAI_QUOTA_CODES:
        out["zai-quota-gate"] = "true"
    if reset_epoch is None:
        return out

    base_now = time.time() if now is None else now
    resume_epoch = max(reset_epoch, base_now) + max(0.0, quota_jitter_s)
    out["zai-reset-epoch"] = str(int(reset_epoch))
    out["zai-resume-epoch"] = str(int(resume_epoch))
    out["retry-after"] = str(max(0, int(math.ceil(resume_epoch - base_now))))
    return out


def _is_zai_quota_gate(meta: Mapping[str, str] | None) -> bool:
    """True when a z.ai response represents plan quota exhaustion."""
    if not meta:
        return False
    return meta.get("zai-quota-gate") == "true" or meta.get("zai-error-code") in _ZAI_QUOTA_CODES


# Anthropic masks an OAuth-entitlement refusal as a 429. The body is a fixed
# short JSON envelope whose `message` is the literal string "Error" — a real
# rate-limit 429 always carries a descriptive sentence instead. 512 bytes is
# ~3x the observed envelope, so a large body short-circuits before the parse.
_ENTITLEMENT_BODY_MAX_BYTES = 512


def _is_entitlement_refusal_body(body: bytes | None) -> bool:
    """True for Anthropic's masked OAuth-entitlement 429 body.

    Measured 17/08/2026 on accounts A/B/C (Claude Max), models opus-5 /
    opus-4-8 / sonnet-5: a ``POST /v1/messages`` on an OAuth (Claude Max/Pro)
    bearer is refused unless the FIRST ``system`` block is verbatim ``You are
    Claude Code, Anthropic's official CLI for Claude.``. Two controls rule out
    presence/size effects — an equal-length one-character decoy ("Claude Kode")
    429s in an alternating ABBA run, and swapping the order of two blocks whose
    total bytes are identical flips 200 ↔ 429. The refusal is::

        429 {"type":"error","error":{"type":"rate_limit_error","message":"Error"}}

    with NO ``anthropic-ratelimit-unified-*`` headers and NO ``Retry-After``.
    Haiku is exempt from the gate, which is what makes the failure read as
    "Anthropic is shedding premium models" when it is a request-shape refusal.
    Waiting never clears it, so callers must not pause, retry, or shrink.
    """
    if not body or len(body) > _ENTITLEMENT_BODY_MAX_BYTES:
        return False
    try:
        payload = _json.loads(body)
    except (TypeError, ValueError):
        return False
    if not isinstance(payload, dict) or payload.get("type") != "error":
        return False
    err = payload.get("error")
    return (
        isinstance(err, dict)
        and err.get("type") == "rate_limit_error"
        and err.get("message") == "Error"
    )


def _is_oauth_entitlement_refusal(
    status: int, meta: Mapping[str, str] | None, body: bytes | bytearray | None
) -> bool:
    """True when a 429 is Anthropic's OAuth entitlement gate, not pushback.

    All four signals must agree, so a genuine budget/concurrency 429 can never
    be mistaken for one: status 429, no ``Retry-After``, no unified-window
    headers on the SAME response, and the fixed masked body envelope.

    ``Retry-After`` is tested for PRESENCE, not for a positive parse. The gate
    never sends the header at all, so ``Retry-After: 0`` (or an unparseable
    value, which ``_parse_retry_after`` also floors to 0) is an upstream that
    DID choose to speak about retrying — that is pushback, and letting it through
    on a ``> 0`` test would hand a real immediate-retry 429 the no-shrink
    exemption (Codex adversarial review, finding 1).

    Callers must additionally scope this to OAuth ``POST /v1/messages`` traffic —
    see ``proxy._is_entitlement_refusal_attempt``. This function is pure and
    cannot see the path, the bearer, or the bearer's cached window state.
    """
    if status != 429:
        return False
    if meta and "retry-after" in meta:
        return False
    if _parse_unified(meta):
        return False
    return _is_entitlement_refusal_body(bytes(body) if body else None)


def _publish_ratelimit_gauges(bid: str, meta: Mapping[str, str]) -> None:
    """Push numeric remaining-headroom headers into Prometheus gauges."""
    for key, gauge in (
        ("anthropic-ratelimit-requests-remaining", M_RATELIMIT_REQUESTS_REMAINING),
        ("anthropic-ratelimit-tokens-remaining", M_RATELIMIT_TOKENS_REMAINING),
    ):
        raw = meta.get(key)
        if raw is None:
            continue
        # A malformed header keeps the gauge's last good reading.
        with contextlib.suppress(TypeError, ValueError):
            gauge.labels(bearer=bid).set(float(raw))


def _parse_unified(meta: Mapping[str, str] | None) -> dict[str, object]:
    """Parse the OAuth unified-window headers into a compact dict.

    Returns {} when none are present (e.g. API-key traffic), which is itself a
    useful signal. utilization is a 0..1 float; reset values are epoch seconds.
    """
    if not meta or not any(k.startswith("anthropic-ratelimit-unified") for k in meta):
        return {}

    def _f(key: str) -> float | None:
        """Parse header ``key`` as a float, or None if absent/unparseable."""
        try:
            v = meta.get(key)
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    def _i(key: str) -> int | None:
        """Parse header ``key`` as an int (via float), or None if unparseable."""
        try:
            v = meta.get(key)
            return int(float(v)) if v is not None else None
        except (TypeError, ValueError):
            return None

    return {
        "status": meta.get("anthropic-ratelimit-unified-status"),
        "reset": _i("anthropic-ratelimit-unified-reset"),
        "representative_claim": meta.get("anthropic-ratelimit-unified-representative-claim"),
        "util_5h": _f("anthropic-ratelimit-unified-5h-utilization"),
        "status_5h": meta.get("anthropic-ratelimit-unified-5h-status"),
        "reset_5h": _i("anthropic-ratelimit-unified-5h-reset"),
        "util_7d": _f("anthropic-ratelimit-unified-7d-utilization"),
        "status_7d": meta.get("anthropic-ratelimit-unified-7d-status"),
        "reset_7d": _i("anthropic-ratelimit-unified-7d-reset"),
        "status_7d_oi": meta.get("anthropic-ratelimit-unified-7d_oi-status"),
        "util_7d_oi": _f("anthropic-ratelimit-unified-7d_oi-utilization"),
        "reset_7d_oi": _i("anthropic-ratelimit-unified-7d_oi-reset"),
    }


def _binding_utilization(unified: Mapping[str, object]) -> float | None:
    """Utilization of the window Anthropic flags as representative.

    Falls back to ``max()`` of the available windows when the representative
    claim is missing or unknown.
    """
    u5h = unified.get("util_5h")
    u7d = unified.get("util_7d")
    claim = unified.get("representative_claim")
    if claim == "five_hour" and u5h is not None:
        return u5h
    if claim == "seven_day" and u7d is not None:
        return u7d
    candidates = [u for u in (u5h, u7d) if u is not None]
    return max(candidates) if candidates else None


def _binding_window(unified: Mapping[str, object]) -> str | None:
    """Name ("5h"/"7d") of the window ``_binding_utilization`` selects.

    Mirrors that helper's selection so the early-warning signal can label which
    window is binding. ``None`` when no utilization is present.
    """
    u5h = unified.get("util_5h")
    u7d = unified.get("util_7d")
    claim = unified.get("representative_claim")
    if claim == "five_hour" and u5h is not None:
        return "5h"
    if claim == "seven_day" and u7d is not None:
        return "7d"
    if u5h is None and u7d is None:
        return None
    if u7d is None:
        return "5h"
    if u5h is None:
        return "7d"
    # Tie-break matches max(): 7d only wins when strictly greater.
    return "7d" if u7d > u5h else "5h"


def _extract_model_from_body(body: bytes | None) -> str:
    """Pull the ``model`` field from a POST /v1/messages JSON body."""
    if not body:
        return ""
    try:
        obj = _json.loads(body)
        return obj.get("model", "") or ""
    except Exception:
        # Last-resort regex if the body isn't quite JSON.
        m = re.search(rb'"model"\s*:\s*"([^"]+)"', body)
        return m.group(1).decode("utf-8", "ignore") if m else ""


def _short_request_hint(body: bytes | None) -> tuple[int | None, bool]:
    """Return ``(max_tokens, has_tools)`` from a POST /v1/messages JSON body.

    Classifies short/latency-sensitive calls (the /goal Stop-hook evaluator:
    small ``max_tokens``, no ``tools``) for the limiter priority lane.
    ``max_tokens`` is None when absent or unparseable so the caller treats it
    as 'not obviously short' — fail-safe: an unknown shape stays in the normal
    lane, never priority, so a giant generation cannot jump the queue by
    accident.
    """
    if not body:
        return None, False
    try:
        obj = _json.loads(body)
    except (ValueError, TypeError):
        return None, False
    if not isinstance(obj, dict):
        return None, False
    mt = obj.get("max_tokens")
    max_tokens = mt if isinstance(mt, int) and not isinstance(mt, bool) else None
    tools = obj.get("tools")
    has_tools = isinstance(tools, list) and len(tools) > 0
    return max_tokens, has_tools


# Match a 'data: {...}' SSE line carrying a `usage` block. Streamed responses
# emit message_start (with input usage) and message_delta (with output usage).
# One nesting level is allowed because OpenAI-compatible endpoints (the z.ai
# GLM and MiMo lanes) put token detail objects inside usage, e.g.
#   "usage":{"prompt_tokens":14,"prompt_tokens_details":{"cached_tokens":0}}
# A flat `[^}]+` stops at the FIRST '}' — the nested-details form would match
# as an unbalanced fragment, fail JSON decode and silently count zero tokens
# on every OpenAI-compat lane (measured: :8766 had no anthropic_tokens_total
# rows at all before this).
_USAGE_RE = re.compile(rb'"usage"\s*:\s*\{(?:[^{}]|\{[^{}]*\})*\}')
_GOOGLE_USAGE_RE = re.compile(rb'"usageMetadata"\s*:\s*\{(?:[^{}]|\{[^{}]*\})*\}')


def _safe_load_usage(raw: bytes) -> dict | None:
    """JSON-decode one matched ``usage`` fragment, or None if it's malformed.

    Returns None instead of raising so the hot-path caller can skip a garbled
    SSE frame without a bare ``except: continue``.
    """
    try:
        obj = _json.loads(raw.split(b":", 1)[1].lstrip())
    except (ValueError, IndexError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


# ponytail: bound the inflated capture; usage beyond 16 MiB of decoded SSE is
# lost exactly like a stream that overflows the 1 MiB raw capture today.
_INFLATE_MAX_BYTES = 16 * 1024 * 1024


def inflate_capture(buf: bytes) -> bytes:
    """Decode a gzip/deflate captured body, tolerating a truncated stream.

    The forwarders pass the upstream body through byte-for-byte
    (``auto_decompress=False``) so the client gets Anthropic's own encoding,
    and Anthropic answers ``Content-Encoding: gzip`` to any client that
    accepts it. The capture is therefore compressed, and a regex over it finds
    no ``usage`` block: every gzip-encoded 200 counted zero tokens with no
    error (measured 02/11/2026: ~4,330 served 200s, token counter frozen).
    ``decompressobj`` rather than ``gzip.decompress`` because the capture is a
    1 MiB HEAD of the stream and may end mid-member. Plain input is returned
    unchanged; an undecodable one too, so a caller can always parse it.
    """
    if buf[:2] == b"\x1f\x8b":
        wbits = 31  # gzip
    elif buf[:1] == b"\x78":
        wbits = 15  # zlib/deflate
    else:
        return buf
    try:
        return zlib.decompressobj(wbits).decompress(buf, _INFLATE_MAX_BYTES)
    except zlib.error:
        return buf


def _parse_sse_usage(buf: bytes) -> dict[str, int]:
    """Extract aggregated usage counts from a buffered SSE response.

    Returns a dict with input/output/cache_read/cache_creation token counts,
    summed across message_start + message_delta usage blocks (Anthropic emits
    both). Malformed usage fragments are skipped. A gzip/deflate capture is
    decoded first (see ``inflate_capture``).
    """
    return _parse_sse_usage_with_cache_tiers(buf)[0]


def _cache_write_split(total: object, details: object) -> tuple[int, int] | None:
    """Verify each usage block separately: mismatches must not cancel across frames."""
    if type(total) is not int or total < 0 or not isinstance(details, dict):
        return None
    short, long = "ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"
    if details.keys() - {short, long}:
        return None
    counts = details.get(short, 0), details.get(long, 0)
    if not all(type(n) is int and n >= 0 for n in counts) or sum(counts) != total:
        return None
    return counts


def _parse_sse_usage_with_cache_tiers(
    buf: bytes,
) -> tuple[dict[str, int], tuple[int, int] | None]:
    """Return the four counters and a verified (5m, 1h) split, or None if unknown."""
    totals = {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0}
    split: tuple[int, int] | None = (0, 0)
    decoded = inflate_capture(buf)
    for match in _USAGE_RE.finditer(decoded):
        usage_obj = _safe_load_usage(match.group(0))
        if usage_obj is None:
            continue
        # Anthropic field names → our shorter labels.
        totals["input"] += int(usage_obj.get("input_tokens") or 0)
        totals["output"] += int(usage_obj.get("output_tokens") or 0)
        totals["cache_read"] += int(usage_obj.get("cache_read_input_tokens") or 0)
        writes = usage_obj.get("cache_creation_input_tokens", 0)
        if type(writes) is int and writes >= 0:
            totals["cache_creation"] += writes
        if split is not None:
            counts = _cache_write_split(writes, usage_obj.get("cache_creation", {}))
            split = None if counts is None else (split[0] + counts[0], split[1] + counts[1])
        # OpenAI-compatible field names (z.ai GLM Coding Plan, MiMo Token
        # Plan). reasoning_tokens live inside completion_tokens already.
        # prompt_tokens is INCLUSIVE of prompt_tokens_details.cached_tokens,
        # so the normalized kinds are DISJOINT and CONSERVE it: input +
        # cache_read == prompt_tokens, clamped on inconsistent payloads
        # (cached > prompt) so nothing is double counted or silently dropped
        # (contract specs/304-openai-conservation).
        prompt = max(0, int(usage_obj.get("prompt_tokens") or 0))
        cached = 0
        details = usage_obj.get("prompt_tokens_details")
        if isinstance(details, dict):
            cached = min(max(0, int(details.get("cached_tokens") or 0)), prompt)
        totals["input"] += prompt - cached
        totals["cache_read"] += cached
        totals["output"] += int(usage_obj.get("completion_tokens") or 0)
    # Gemini repeats a CUMULATIVE usageMetadata on every chunk: keep the last one
    # that counts tokens, never the sum. promptTokenCount includes the cached part.
    last: dict = {}
    for match in _GOOGLE_USAGE_RE.finditer(decoded):
        usage_obj = _safe_load_usage(match.group(0))
        if usage_obj and "promptTokenCount" in usage_obj:
            last = usage_obj
    prompt = max(0, int(last.get("promptTokenCount") or 0))
    cached = min(max(0, int(last.get("cachedContentTokenCount") or 0)), prompt)
    totals["input"] += prompt - cached
    totals["cache_read"] += cached
    totals["output"] += int(last.get("candidatesTokenCount") or 0)
    totals["output"] += int(last.get("thoughtsTokenCount") or 0)
    return totals, split
