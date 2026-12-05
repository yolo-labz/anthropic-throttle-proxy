"""Final-wire fence for the explicitly configured promotional-credit lane.

The existing gateway credential reader is used only inside the process. No key
material, fingerprint, request headers or payload content is logged here.
A configured promotional lane does not gain send authority from a route label.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping

from . import config
from .prospective_refusal import ProspectiveRefusal, RefusalReason
from .prospective_runtime import LocalProspectiveRefusal

_MESSAGES_URL = "https://api.anthropic.com/v1/messages"


def _refuse():
    return LocalProspectiveRefusal(ProspectiveRefusal(RefusalReason.UNKNOWN, 60, "credit-grant"))


def _header_values(headers, name):
    if not isinstance(headers, Mapping):
        raise _refuse()
    values = [value for key, value in headers.items() if str(key).lower() == name]
    if any(not isinstance(value, str) for value in values):
        raise _refuse()
    return values


def _owned_wire_key(selected, headers):
    # This function is reached only under explicit promotional-credit policy.
    # A selected label is a claim requiring verification, never proof of key
    # ownership. Explicit unrelated client keys retain their normal path.
    from . import proxy

    claimed = getattr(selected, "credential_source", None) == config.API_KEY_LABEL
    keys = _header_values(headers, "x-api-key")
    auth = _header_values(headers, "authorization")
    if not proxy._metered_lane_bound():
        # A promotional policy cannot be applied to a different provider.
        if claimed:
            raise _refuse()
        return None
    owned = proxy._owned_api_key_token()
    if owned is None:
        if config.PI_FABLE_GRANT_ONLY and not claimed and not keys and len(auth) == 1:
            from . import accounts

            source = getattr(selected, "credential_source", None)
            for account in accounts.routing_snapshot():
                token = account.get("token")
                if (
                    source
                    and account.get("label") == source
                    and isinstance(token, str)
                    and account.get("credential_kind") != "static"
                    and hmac.compare_digest(auth[0].encode(), ("Bearer " + token).encode())
                ):
                    return None
        if claimed or (config.API_KEY_FILE and (keys or auth)):
            raise _refuse()
        return None

    def matches(value):
        return hmac.compare_digest(value.encode("utf-8"), owned.encode("utf-8"))

    matched_key = any(matches(value) for value in keys)
    matched_bearer = any(
        value.lower().startswith("bearer ") and matches(value[7:]) for value in auth
    )
    if not (claimed or matched_key or matched_bearer):
        return None
    # Only a single official x-api-key header, with no conflicting credential,
    # may be used for this initially supported paid Messages route.
    if not claimed or not matched_key or len(keys) != 1 or auth:
        raise _refuse()
    return owned


def owned_reservation(runtime, selected, *, method, url, headers, body):
    """Return the existing runtime's one grant permit, or None for other lanes."""
    if not config.PROMOTIONAL_CREDIT_ONLY:
        return None
    owned = _owned_wire_key(selected, headers)
    if owned is None:
        return None
    if (
        method != "POST"
        or not (
            url == _MESSAGES_URL
            or (
                url == _MESSAGES_URL + "?beta=true"
                and getattr(runtime, "pi_fable_payload", lambda *_: None)(selected, body)
                is not None
            )
        )
        or getattr(selected, "internal_probe", None) is not False
        or getattr(selected, "topology", None) != "direct"
        or getattr(selected, "endpoint", None) != "https://api.anthropic.com"
        or _header_values(headers, "anthropic-beta")
        or any(value.lower() != "identity" for value in _header_values(headers, "content-encoding"))
    ):
        raise _refuse()
    versions = _header_values(headers, "anthropic-version")
    if len(versions) != 1:
        raise _refuse()
    # No separate ledger or permit. The same app-owned runtime verifies the
    # exact credential binding and reserves before the physical transport.
    reserve = getattr(runtime, "reserve_owned_credit", None)
    if not callable(reserve):
        raise _refuse()
    return reserve(
        selected,
        body,
        credential_sha256=hashlib.sha256(owned.encode("utf-8")).hexdigest(),
        api_version=versions[0],
    )


def reject_owned_probe(selected, headers):
    """Diagnostic inference has no promotional-grant admission path."""
    if config.PROMOTIONAL_CREDIT_ONLY and _owned_wire_key(selected, headers) is not None:
        raise _refuse()
