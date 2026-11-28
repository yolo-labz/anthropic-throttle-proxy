"""Fail-closed Serve admission, using actual aiohttp request/header semantics."""

from unittest.mock import Mock

import pytest
from aiohttp.test_utils import make_mocked_request
from multidict import CIMultiDict

from anthropic_throttle_proxy.ui import auth
from anthropic_throttle_proxy.ui.observatory_live_access import (
    ENV,
    allow_tailscale_serve_live_read,
)

HOST = "desktop.tailf59220.ts.net:18766"
IDENTITY = "fixture-user@example.invalid"


def request(*, peer=("127.0.0.1", 49152), method="GET", path="/ui/observatory/live", headers=None):
    transport = Mock()
    transport.get_extra_info.side_effect = lambda name, default=None: (
        peer if name == "peername" else default
    )
    return make_mocked_request(
        method,
        path,
        transport=transport,
        headers=CIMultiDict(
            headers
            if headers is not None
            else [
                ("X-Forwarded-Host", HOST),
                ("Tailscale-User-Login", IDENTITY),
                ("X-Forwarded-For", "100.100.100.100"),
                ("X-Forwarded-Proto", "https"),
            ]
        ),
    )


@pytest.fixture(autouse=True)
def isolated_opt_in(monkeypatch):
    monkeypatch.setenv(ENV, HOST)
    monkeypatch.delenv(auth.ENV, raising=False)


@pytest.mark.parametrize("path", ["/ui/observatory", "/ui/observatory/live"])
@pytest.mark.parametrize("peer", [("127.0.0.1", 49152), ("::1", 49152, 0, 0)])
def test_exact_private_serve_read_uses_socket_identity_without_mutating_headers(path, peer):
    req = request(path=path, peer=peer)
    before = list(req.headers.items())
    assert allow_tailscale_serve_live_read(req)
    assert list(req.headers.items()) == before
    assert auth.is_local(req) is False  # The existing global forwarded-peer rule is untouched.


@pytest.mark.parametrize(
    "configured",
    [
        None,
        "",
        " ",
        "https://" + HOST,
        HOST + "/",
        HOST + ",other",
        "desktop.tailf59220.ts.net",
        "desktop.tailf59220.ts.net:0",
        "desktop.tailf59220.ts.net:65536",
        "desktop.tailf59220.ts.net:018766",
        "desktop..ts.net:18766",
        "-desktop.tailf59220.ts.net:18766",
    ],
)
def test_admission_requires_one_explicit_valid_dns_host_and_port(monkeypatch, configured):
    if configured is None:
        monkeypatch.delenv(ENV)
    else:
        monkeypatch.setenv(ENV, configured)
    assert allow_tailscale_serve_live_read(request()) is False


@pytest.mark.parametrize(
    "peer",
    [
        ("192.0.2.10", 443),
        ("100.100.100.100", 443),
        ("10.0.0.1", 443),
        ("2001:db8::1", 443, 0, 0),
        ("not-an-ip", 443),
        None,
        "fixture-unix-socket",
    ],
)
def test_remote_or_missing_socket_peer_cannot_self_assert_serve_identity(peer):
    assert allow_tailscale_serve_live_read(request(peer=peer)) is False


def test_request_remote_override_does_not_replace_actual_socket_peer():
    req = request(peer=("192.0.2.10", 443)).clone(remote="127.0.0.1")
    assert req.remote == "127.0.0.1"
    assert allow_tailscale_serve_live_read(req) is False


@pytest.mark.parametrize(
    "host_headers",
    [
        [],
        [("X-Forwarded-Host", "")],
        [("X-Forwarded-Host", " ")],
        [("X-Forwarded-Host", HOST + ",evil.invalid:18766")],
        [("X-Forwarded-Host", HOST), ("x-forwarded-host", HOST)],
        [("X-Forwarded-Host", HOST.replace(":18766", ":18771"))],
        [("X-Forwarded-Host", "evil.invalid:18766")],
        [("X-Forwarded-Host", "https://" + HOST)],
        [("X-Forwarded-Host", " " + HOST)],
        [("X-Forwarded-Host", HOST + " ")],
        [("X-Forwarded-Host", HOST.upper())],
    ],
)
def test_missing_malformed_duplicate_or_nonliteral_forwarded_host_is_rejected(host_headers):
    req = request(headers=host_headers + [("Tailscale-User-Login", IDENTITY)])
    assert allow_tailscale_serve_live_read(req) is False


@pytest.mark.parametrize(
    "identity_headers",
    [
        [],
        [("Tailscale-User-Login", "")],
        [("Tailscale-User-Login", " ")],
        [("Tailscale-User-Login", IDENTITY + ",another@example.invalid")],
        [("Tailscale-User-Login", IDENTITY), ("tailscale-user-login", IDENTITY)],
        [("Tailscale-User-Login", "\t" + IDENTITY)],
        [("Tailscale-User-Login", IDENTITY + "\nother")],
        [("Tailscale-User-Login", IDENTITY + "\x7f")],
        [("Tailscale-User-Login", "x" * 4097)],
    ],
)
def test_missing_malformed_duplicate_or_empty_user_identity_is_rejected(identity_headers):
    req = request(headers=[("X-Forwarded-Host", HOST)] + identity_headers)
    assert allow_tailscale_serve_live_read(req) is False


@pytest.mark.parametrize("method", ["HEAD", "POST", "PUT", "DELETE", "OPTIONS"])
def test_no_non_get_method_is_admitted(method):
    assert allow_tailscale_serve_live_read(request(method=method)) is False


@pytest.mark.parametrize(
    "path",
    [
        "/ui",
        "/ui/config",
        "/ui/observatory/",
        "/ui/observatory/live/other",
        "/__throttle/health",
        "/metrics",
    ],
)
def test_no_other_ui_or_proxy_path_is_admitted(path):
    assert allow_tailscale_serve_live_read(request(path=path)) is False


def test_a_configured_application_token_gate_remains_authoritative(monkeypatch, tmp_path):
    token = tmp_path / "fixture-ui-token"
    token.write_text("only-a-test-token")
    monkeypatch.setenv(auth.ENV, str(token))
    req = request()
    assert auth.current_gate().enabled
    assert allow_tailscale_serve_live_read(req) is False
    with_token = request(
        headers=list(req.headers.items()) + [(auth.AUTH_HEADER, "only-a-test-token")]
    )
    assert allow_tailscale_serve_live_read(with_token) is False


def test_an_enabled_but_unreadable_application_gate_still_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setenv(auth.ENV, str(tmp_path / "missing-ui-token"))
    assert auth.current_gate().enabled
    assert allow_tailscale_serve_live_read(request()) is False


def test_tagged_device_capability_or_display_name_is_not_a_user_identity():
    req = request(
        headers=[
            ("X-Forwarded-Host", HOST),
            ("Tailscale-User-Name", "Synthetic fixture"),
            ("Tailscale-App-Capabilities", '{"fixture.invalid/cap/read":[{}]}'),
        ]
    )
    assert allow_tailscale_serve_live_read(req) is False


def test_forwarded_origin_does_not_select_the_allowed_host(monkeypatch):
    monkeypatch.setenv(ENV, "other-device.tailf59220.ts.net:18766")
    assert allow_tailscale_serve_live_read(request()) is False
