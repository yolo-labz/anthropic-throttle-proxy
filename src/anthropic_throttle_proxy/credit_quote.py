"""Conservative monetary admission for explicitly attested direct API traffic.

Rates are maximum USD millionths per million tokens over the *whole* allowed
provider tariff (including all context tiers). The input limit is an attested
hard maximum of billable input tokens, never a byte/4 estimate. This module
does not discover funding, authenticate credentials or enable a route.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from dataclasses import dataclass

from .credit_cycle import CreditRefusal

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}\Z")
_MAX_BODY = 16 * 1024 * 1024
_MILLION = 1_000_000


def positive(value: object) -> bool:
    return type(value) is int and value > 0


def digest(value: object) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def identity(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 256 and not any(ord(c) < 32 for c in value)


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CreditRefusal("duplicate request field")
        result[key] = value
    return result


def _reject_constant(_value):
    raise CreditRefusal("nonfinite JSON")


def _text(value: object) -> bool:
    return isinstance(value, str)


def _content(value: object, *, system: bool = False) -> bool:
    if _text(value):
        return True
    if not isinstance(value, list) or not value:
        return False
    for block in value:
        if not isinstance(block, dict):
            return False
        kind = block.get("type")
        if kind == "text":
            if set(block) != {"type", "text"} or not _text(block["text"]):
                return False
        elif not system and kind == "tool_use":
            if (
                set(block) != {"type", "id", "name", "input"}
                or not identity(block["id"])
                or not identity(block["name"])
                or not isinstance(block["input"], dict)
            ):
                return False
        elif not system and kind == "tool_result":
            if (
                not {"type", "tool_use_id", "content"} <= block.keys()
                or not block.keys() <= {"type", "tool_use_id", "content", "is_error"}
                or not identity(block["tool_use_id"])
                or ("is_error" in block and type(block["is_error"]) is not bool)
            ):
                return False
            content = block["content"]
            if not (
                _text(content)
                or isinstance(content, list)
                and all(
                    isinstance(x, dict)
                    and set(x) == {"type", "text"}
                    and x["type"] == "text"
                    and _text(x["text"])
                    for x in content
                )
            ):
                return False
        else:
            # No server tools, documents, images, thinking history, implicit
            # cache modifiers, remote content or unpriced multimodal charges.
            return False
    return True


def _tools(value: object) -> bool:
    if not isinstance(value, list):
        return False
    for tool in value:
        if not isinstance(tool, dict):
            return False
        if not {"name", "input_schema"} <= tool.keys():
            return False
        if not tool.keys() <= {"name", "description", "input_schema", "strict", "type"}:
            return False
        if (
            not identity(tool["name"])
            or not isinstance(tool["input_schema"], dict)
            or ("description" in tool and not _text(tool["description"]))
            or ("strict" in tool and type(tool["strict"]) is not bool)
            or ("type" in tool and tool["type"] != "custom")
        ):
            return False
    return True


def decode_payload(body: bytes) -> dict:
    if not isinstance(body, bytes) or not body or len(body) > _MAX_BODY:
        raise CreditRefusal("missing or oversized final body")
    try:
        payload = json.loads(body, object_pairs_hook=_object, parse_constant=_reject_constant)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise CreditRefusal("unaccountable final body") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("model"), str):
        raise CreditRefusal("unaccountable request shape")
    return payload


def _pi_cache_block(block):
    if not isinstance(block, dict) or "cache_control" not in block:
        return block
    control = block["cache_control"]
    if control not in (
        {"type": "ephemeral"},
        {"type": "ephemeral", "ttl": "5m"},
        {"type": "ephemeral", "ttl": "1h"},
    ):
        raise CreditRefusal("unpriced prompt cache")
    return {k: v for k, v in block.items() if k != "cache_control"}


def _pi_block(block, role):
    block = _pi_cache_block(block)
    if not isinstance(block, dict):
        return block
    if (
        role == "assistant"
        and block.keys() == {"type", "thinking", "signature"}
        and block["type"] == "thinking"
        and isinstance(block["thinking"], str)
        and isinstance(block["signature"], str)
        and block["signature"]
    ):
        return {"type": "text", "text": block["thinking"]}
    if (
        role in {"user", "tool_result"}
        and block.keys() == {"type", "source"}
        and block["type"] == "image"
    ):
        source = block["source"]
        if (
            not isinstance(source, dict)
            or source.keys() != {"type", "media_type", "data"}
            or source["type"] != "base64"
            or source["media_type"] not in ("image/jpeg", "image/png", "image/webp", "image/gif")
            or not isinstance(source["data"], str)
            or not source["data"]
        ):
            raise CreditRefusal("unsupported image source")
        try:
            base64.b64decode(source["data"], validate=True)
        except (binascii.Error, ValueError):
            raise CreditRefusal("invalid inline image") from None
        # Vision is metered as input tokens within the attested whole-model bound.
        return {"type": "text", "text": ""}
    if (
        role == "user"
        and block.get("type") == "tool_result"
        and isinstance(block.get("content"), list)
    ):
        return {**block, "content": [_pi_block(b, "tool_result") for b in block["content"]]}
    return block


def _pi_message(message):
    if not isinstance(message, dict) or not isinstance(message.get("content"), list):
        return message
    return {**message, "content": [_pi_block(b, message.get("role")) for b in message["content"]]}


def _pi_tool(tool):
    tool = _pi_cache_block(tool)
    if isinstance(tool, dict) and "eager_input_streaming" in tool:
        if type(tool["eager_input_streaming"]) is not bool:
            raise CreditRefusal("invalid client tool streaming flag")
        return {k: v for k, v in tool.items() if k != "eager_input_streaming"}
    return tool


def _pi_validation_view(payload):
    # The wire bytes and their digest are unchanged. Only tariff-covered
    # features are removed from the view passed to the standard shape checks.
    if payload.get("model") != "claude-fable-5-2":
        raise CreditRefusal("unattested Pi model")
    thinking = payload.get("thinking")
    effort = payload.get("output_config")
    if thinking not in ({"type": "adaptive"}, {"type": "adaptive", "display": "summarized"}):
        raise CreditRefusal("unsupported adaptive thinking")
    if effort not in ({"effort": "high"}, {"effort": "max"}):
        raise CreditRefusal("unsupported adaptive effort")
    if payload.get("service_tier") != "standard_only":
        raise CreditRefusal("unsupported service tier")
    view = {
        k: v for k, v in payload.items() if k not in {"thinking", "output_config", "service_tier"}
    }
    if isinstance(view.get("messages"), list):
        view["messages"] = [_pi_message(m) for m in view["messages"]]
    if isinstance(view.get("system"), list):
        view["system"] = [_pi_cache_block(b) for b in view["system"]]
    if isinstance(view.get("tools"), list):
        view["tools"] = [_pi_tool(t) for t in view["tools"]]
    return view


def _validate_payload(body: bytes, *, pi_adaptive_cache: bool = False) -> dict:
    payload = decode_payload(body)
    if pi_adaptive_cache:
        payload = _pi_validation_view(payload)
    required = {"model", "max_tokens", "messages"}
    allowed = required | {
        "system",
        "tools",
        "tool_choice",
        "stream",
        "temperature",
        "top_p",
        "top_k",
        "stop_sequences",
        "metadata",
    }
    if (
        not isinstance(payload, dict)
        or not required <= payload.keys()
        or not payload.keys() <= allowed
        or not isinstance(payload["model"], str)
        or not _MODEL.fullmatch(payload["model"])
        or not positive(payload["max_tokens"])
    ):
        raise CreditRefusal("unaccountable request shape")
    messages = payload["messages"]
    if not isinstance(messages, list) or not messages:
        raise CreditRefusal("missing messages")
    for message in messages:
        if (
            not isinstance(message, dict)
            or set(message) != {"role", "content"}
            or message["role"] not in ("user", "assistant")
            or not _content(message["content"])
        ):
            raise CreditRefusal("unaccountable message content")
    if "system" in payload and not _content(payload["system"], system=True):
        raise CreditRefusal("unaccountable system content")
    if "tools" in payload and not _tools(payload["tools"]):
        raise CreditRefusal("unsupported or provider-billed tool")
    if "stream" in payload and type(payload["stream"]) is not bool:
        raise CreditRefusal("invalid stream flag")
    if "tool_choice" in payload:
        choice = payload["tool_choice"]
        if (
            not isinstance(choice, dict)
            or choice.get("type") not in ("auto", "any", "tool", "none")
            or not choice.keys() <= {"type", "name", "disable_parallel_tool_use"}
            or (choice.get("type") == "tool" and not identity(choice.get("name")))
            or (
                "disable_parallel_tool_use" in choice
                and type(choice["disable_parallel_tool_use"]) is not bool
            )
        ):
            raise CreditRefusal("unsupported tool choice")
    # No arbitrary extension objects: future priced features require a new
    # explicit shape and an updated, independently accepted rate receipt.
    if "metadata" in payload:
        metadata = payload["metadata"]
        if (
            not isinstance(metadata, dict)
            or not metadata.keys() <= {"user_id"}
            or not all(_text(v) for v in metadata.values())
        ):
            raise CreditRefusal("unsupported metadata")
    if "stop_sequences" in payload and (
        not isinstance(payload["stop_sequences"], list)
        or not all(_text(v) for v in payload["stop_sequences"])
    ):
        raise CreditRefusal("invalid stop sequences")
    for key in ("temperature", "top_p", "top_k"):
        if key in payload and (
            type(payload[key]) not in (int, float) or not 0 <= payload[key] <= 1_000_000
        ):
            raise CreditRefusal("invalid sampling parameter")
    return payload


@dataclass(frozen=True)
class AttestedRate:
    """A model-specific upper-bound tariff, not an ordinary estimated price row.

    The caller must independently authenticate the cited evidence, including
    the hard total billable-input limit, maximum output, all tariff tiers,
    any automatic input discounts/surcharges and the exact API feature set.
    No live rate table is supplied by this candidate.
    """

    model: str
    max_billable_input_tokens: int
    max_output_tokens: int
    max_input_rate_micros_per_million: int
    max_output_rate_micros_per_million: int
    valid_from: int
    valid_until: int
    evidence_sha256: str
    pi_adaptive_cache: bool = False

    def __post_init__(self):
        if (
            not isinstance(self.model, str)
            or not _MODEL.fullmatch(self.model)
            or not all(
                positive(v)
                for v in (
                    self.max_billable_input_tokens,
                    self.max_output_tokens,
                    self.max_input_rate_micros_per_million,
                    self.max_output_rate_micros_per_million,
                    self.valid_from,
                    self.valid_until,
                )
            )
            or self.valid_until <= self.valid_from
            or type(self.pi_adaptive_cache) is not bool
            or (
                self.pi_adaptive_cache
                and (
                    self.model != "claude-fable-5-2"
                    or self.max_input_rate_micros_per_million < 16_000_000
                    or self.max_output_rate_micros_per_million < 40_000_000
                )
            )
            or not digest(self.evidence_sha256)
        ):
            raise CreditRefusal("invalid rate attestation")


@dataclass(frozen=True)
class MoneyQuote:
    model: str
    payload_sha256: str
    rate_evidence_sha256: str
    upper_bound_micros: int
    valid_until: int


def quote(body: bytes, rate: AttestedRate, *, now: int) -> MoneyQuote:
    if (
        not isinstance(rate, AttestedRate)
        or type(now) is not int
        or not rate.valid_from <= now < rate.valid_until
    ):
        raise CreditRefusal("missing or stale rate attestation")
    payload = _validate_payload(body, pi_adaptive_cache=rate.pi_adaptive_cache)
    if payload["model"] != rate.model:
        raise CreditRefusal("exact model not attested")
    if payload["max_tokens"] > rate.max_output_tokens:
        raise CreditRefusal("output limit exceeds attestation")
    # Round up once, in integer USD millionths. Full hard input bound
    # intentionally replaces the uncalibrated request tokenizer.
    numerator = (
        rate.max_billable_input_tokens * rate.max_input_rate_micros_per_million
        + payload["max_tokens"] * rate.max_output_rate_micros_per_million
    )
    upper = (numerator + _MILLION - 1) // _MILLION
    if not positive(upper):
        raise CreditRefusal("invalid charge bound")
    return MoneyQuote(
        rate.model, hashlib.sha256(body).hexdigest(), rate.evidence_sha256, upper, rate.valid_until
    )
