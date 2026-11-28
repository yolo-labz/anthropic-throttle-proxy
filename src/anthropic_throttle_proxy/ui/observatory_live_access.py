"""Explicit Serve identity admission for the two read-only live Observatory views.

Deployment opt-in: THROTTLE_UI_TAILSCALE_SERVE_HOST must name the exact public
Serve DNS host and port, for example desktop.tailf59220.ts.net:18766.

Tailscale documents that Serve replaces client-supplied identity headers for
tailnet users; Funnel and tagged-device traffic do not supply user identity.
Its backend must be limited to localhost, with local services trusted, because
a direct caller could otherwise forge those headers. This helper uses the
actual socket peer and does not cryptographically authenticate local processes.
It assumes that the configured private Serve listener supplies the headers.
Source: https://tailscale.com/docs/features/tailscale-serve#identity-headers

This opt-in never replaces an enabled application token gate, authorizes writes
or other UI routes, grants app capabilities, or changes the global local check.
"""

from __future__ import annotations

import ipaddress
import os
import re

from aiohttp import web

from . import auth

ENV = "THROTTLE_UI_TAILSCALE_SERVE_HOST"
_PATHS = frozenset({"/ui/observatory", "/ui/observatory/live"})
_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def _configured_host() -> str | None:
    value = os.environ.get(ENV, "")
    host, separator, port = value.rpartition(":")
    if (
        not separator
        or not host
        or len(host) > 253
        or not port.isascii()
        or not port.isdecimal()
        or len(port) > 5
        or not 1 <= int(port) <= 65535
        or str(int(port)) != port
        or any(_DNS_LABEL.fullmatch(label) is None for label in host.split("."))
    ):
        return None
    return value


def _single_header(request: web.Request, name: str) -> str | None:
    values = request.headers.getall(name, ())
    if len(values) != 1:
        return None
    value = values[0]
    if (
        not value
        or len(value) > 4096
        or value != value.strip()
        or "," in value
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        return None
    return value


def _socket_is_loopback(request: web.Request) -> bool:
    transport = request.transport
    peer = transport.get_extra_info("peername") if transport is not None else None
    if not isinstance(peer, tuple) or len(peer) not in (2, 4) or not isinstance(peer[0], str):
        return False
    try:
        return ipaddress.ip_address(peer[0]).is_loopback
    except ValueError:
        return False


def allow_tailscale_serve_live_read(request: web.Request) -> bool:
    """Recognize only the explicitly configured private Serve read path.

    The caller still applies the normal UI guard, route validation, and typed
    live-payload validation. No user identity or header value is returned/logged.
    """
    expected = _configured_host()
    if (
        expected is None
        or request.method != "GET"
        or request.path not in _PATHS
        or auth.current_gate().enabled
        or not _socket_is_loopback(request)
    ):
        return False
    return (
        _single_header(request, "X-Forwarded-Host") == expected
        and _single_header(request, "Tailscale-User-Login") is not None
    )
