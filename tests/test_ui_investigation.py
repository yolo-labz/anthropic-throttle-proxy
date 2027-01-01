"""Offline full-page trips and the actual HTMX requests they declare."""

import json
import re
from datetime import datetime
from html import unescape
from pathlib import Path
from urllib.parse import urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from ui_render import _EMPTY_CONTEXT

from anthropic_throttle_proxy.ui import auth, routes, usage

PAGES = ("/ui", "/ui/tokens", "/ui/gateway")
QUERY = "?lane=zai&from=2026-11-08&to=2026-11-08"
FIXTURE = Path(__file__).parents[1] / "specs/380-usage-panel/usage-summary.v1.example.json"
HX = {"HX-Request": "true"}


@pytest.fixture
async def client(monkeypatch):
    async def view(*, source=None, **kwargs):
        return {
            **_EMPTY_CONTEXT,
            "central_url": "(direct)",
            "source_choice": source,
            "workload_choices": ["mimo"],
        }

    now = datetime.fromisoformat("2026-11-12T12:00:00Z").timestamp()
    monkeypatch.setattr(usage.time, "time", lambda: now)
    monkeypatch.setattr(routes, "_collect_view", view)
    monkeypatch.setattr(usage, "_cache", {"key": None, "result": (None, None)})
    monkeypatch.setattr(routes._fleet.config, "FLEET_HEALTH_URLS", "east:http://example.test")
    monkeypatch.setenv(usage.ENV, str(FIXTURE))
    monkeypatch.setattr(auth, "current_gate", lambda: auth.Gate(enabled=True, token=None))
    app = web.Application()
    routes.attach_ui(app)
    usage.attach_usage(app)
    app.on_startup.clear()
    app.on_cleanup.clear()
    async with TestClient(TestServer(app)) as session:
        yield session


def header(html):
    return unescape(html.split("<header>", 1)[1].split("</header>", 1)[0])


async def test_follow_real_links_reload_and_revisit_without_shared_state(client):
    initial = header(await (await client.get("/ui")).text())
    action, form = re.search(
        r'<form method="get" action="([^"]+)"[^>]*>(.*?)</form>', initial, re.S
    ).groups()
    names = re.findall(r'<(?:select|input) [^>]*name="([^"]+)"', form)
    assert names == ["lane", "from", "to"] and form.count("<label>") == 3
    assert '<button type="submit">' in form and form.count('type="date"') == 2
    assert '<option value="zai">' in form and "p2V" not in form and "codex:a" not in form
    fields = zip(names, ("zai", "2026-11-08", "2026-11-08"), strict=True)
    url = action + "?" + urlencode(list(fields))
    assert url == "/ui" + QUERY
    history = []
    for path, target in zip(PAGES, (*PAGES[1:], PAGES[0]), strict=True):
        history.append(url)
        response = await client.get(url, allow_redirects=False)
        assert response.status == 200
        html = await response.text()
        nav = header(html)
        links = re.findall(r'<a href="([^"]+)"', nav.split("</nav>")[0])
        assert links == [p + QUERY for p in PAGES] + ["/ui/observatory"]
        url = links[PAGES.index(target)]
        assert f'href="{path}{QUERY}" aria-current="page"' in nav
        assert f'method="get" action="{path}"' in nav and f'href="{path}">Clear' in nav
        assert 'value="zai" selected' in nav and nav.count('value="2026-11-08"') == 2
        assert "08/11/2026" in nav and "America/Recife" in nav
        assert "hx-get=" not in nav and "hx-push-url" not in html
        assert response.headers["Cache-Control"] == "private, no-store"
        assert response.headers["Referrer-Policy"] == "no-referrer"
        if path != "/ui/gateway":
            assert f'class="ov-brand" href="/ui{QUERY}"' in nav
        if path != "/ui/tokens":
            assert "unavailable" in nav and "unfiltered" in nav
        else:
            assert "Cache health is unfiltered" in html
        again = await client.get(history[-1])
        assert header(await again.text()) == nav
    assert url == history[0]
    await client.get("/ui?lane=anthropic")
    for url in reversed(history):
        assert 'value="zai" selected' in header(await (await client.get(url)).text())


async def test_usage_swap_scopes_both_roles_and_totals_not_the_cached_summary(client):
    html = await (await client.get("/ui/tokens" + QUERY)).text()
    url = unescape(re.search(r'id="usage"[^>]+hx-get="([^"]+)"', html)[1])
    assert url == "/ui/usage" + QUERY
    response = await client.get(url, headers=HX)
    body = await response.text()
    assert response.headers["Cache-Control"] == "private, no-store"
    assert body.count("<code>zai</code>") == 2 and "claude-opus" not in body
    assert "95000" in body and "61000" not in body and "unknown" in body
    assert "08/11/2026 00:00" in body and "stale" in body
    assert "not a daily total" in body
    other = await (await client.get("/ui/usage?lane=anthropic", headers=HX)).text()
    assert "claude-opus" in other and "glm-5.3" not in other and "91500" in other
    all_rows = await (await client.get("/ui/usage", headers=HX)).text()
    assert "claude-opus" in all_rows and "glm-5.3" in all_rows and "198500" in all_rows
    assert "<form" not in body and "hx-swap-oob" not in body


@pytest.mark.parametrize(
    "query",
    [
        "lane=codex%3Aa",
        "lane=12345678",
        "lane=%3Cscript%3Eprivate%3C/script%3E",
        "lane=zai&lane=anthropic",
        "lane=zai&bearer=private",
        "account=private",
        "pane=private",
        "source=private",
        "source=local&next=private",
        "from=2026-11-08",
        "to=2026-11-08",
        "from=20261108&to=2026-11-09",
        "from=2026-02-29&to=2026-03-01",
        "from=2026-11-09&to=2026-11-08",
        "from=2026-11-08&to=2026-11-08&to=2026-11-08",
    ],
)
async def test_malformed_or_private_never_redirect_reflect_or_fall_back(client, query):
    for path in (*PAGES, "/ui/usage"):
        response = await client.get(f"{path}?{query}", allow_redirects=False)
        assert response.status == 400 and "Location" not in response.headers
        body = await response.text()
        assert "Filters unavailable" in body and "Clear filters" in body
        assert "private" not in body
        assert all(item not in body for item in ("codex:a", "12345678", "hx-get", "<script"))
        assert response.headers["Cache-Control"] == "private, no-store"


async def test_gate_precedes_selection(client):
    remote = {"X-Forwarded-For": "192.0.2.1"}
    for path in (*PAGES, "/ui/usage"):
        response = await client.get(path + QUERY, headers=remote, allow_redirects=False)
        assert response.status == 303 and response.headers["Location"] == auth.LOGIN_PATH
        denied = await client.get(path + "?account=private", headers={**remote, **HX})
        assert denied.status == 401


async def test_legacy_sibling_is_not_a_public_provider(client):
    legacy = await client.get("/ui?source=east", allow_redirects=False)
    assert legacy.status == 302 and legacy.headers["Location"] == "/ui/gateway?source=east"
    assert (await client.get("/ui?lane=east")).status == 400
    assert (await client.get("/ui/tokens?source=east")).status == 400


async def test_picker_is_gateway_local_and_polls_cannot_replace_the_filters(client):
    html = await (await client.get("/ui/gateway" + QUERY + "&source=mimo")).text()
    nav = header(html)
    assert 'name="source" value="mimo"' in nav
    assert 'href="/ui/gateway?source=mimo">Clear' in nav
    assert f'href="/ui/tokens{QUERY}"' in nav and f'href="/ui{QUERY}"' in nav
    assert f'href="/ui/gateway?source=local&{QUERY[1:]}"' in unescape(html)
    assert 'hx-get="/ui/stats?source=mimo"' in html and 'hx-target="#stats"' in html
    for path in ("/ui/overview", "/ui/stats?source=mimo"):
        fragment = await (await client.get(path, headers=HX)).text()
        assert "Investigation filters" not in fragment and '<nav class="site-nav"' not in fragment
        old = await client.get(path + ("&" if "?" in path else "?") + "rev=old", headers=HX)
        assert old.headers["HX-Refresh"] == "true"


@pytest.mark.parametrize(
    ("start", "end", "inside"),
    [
        ("2026-11-08T03:00:00Z", "2026-11-09T02:59:59Z", True),
        ("2026-11-08T02:59:59Z", "2026-11-09T02:59:59Z", False),
        ("2026-11-08T03:00:00Z", "2026-11-09T03:00:00Z", False),
    ],
)
async def test_both_coverage_endpoints_must_fit_recife_days(
    client, monkeypatch, tmp_path, start, end, inside
):
    doc = json.loads(FIXTURE.read_text())
    doc["coverage"].update(window_start=start, window_end=end)
    doc["generated_at"] = end
    report = tmp_path / "report.json"
    report.write_text(json.dumps(doc))
    monkeypatch.setenv(usage.ENV, str(report))
    body = await (await client.get("/ui/usage" + QUERY, headers=HX)).text()
    assert ("glm-5.3" in body) == inside
    if not inside:
        assert "Widen or clear the dates" in body and "<table" not in body
    wider = await client.get("/ui/usage?from=2026-11-07&to=2026-11-09", headers=HX)
    assert "198500" in await wider.text()


async def test_missing_recife_zone_never_substitutes_the_host_timezone(client, monkeypatch):
    def missing(zone):
        assert zone == "America/Recife"
        raise usage.ZoneInfoNotFoundError(zone)

    monkeypatch.setattr(usage, "ZoneInfo", missing)
    body = await (await client.get("/ui/usage" + QUERY, headers=HX)).text()
    assert "Recife time unavailable" in body and "<table" not in body


async def test_form_blanks_are_optional_and_never_become_shared_defaults(client):
    filtered = await client.get("/ui/tokens?lane=zai&from=&to=")
    assert 'hx-get="/ui/usage?lane=zai"' in await filtered.text()
    reset = await client.get("/ui/tokens?lane=&from=&to=")
    html = await reset.text()
    assert 'hx-get="/ui/usage"' in html and "Clear filters" not in header(html)


async def test_absent_provider_or_report_has_no_substitute(client, monkeypatch):
    body = await (await client.get("/ui/usage?lane=openai-api", headers=HX)).text()
    assert "No rows for this provider" in body and "gpt-" not in body
    assert "<table" not in body
    monkeypatch.delenv(usage.ENV)
    page = await (await client.get("/ui/tokens" + QUERY)).text()
    assert "Filtered usage unavailable" in page and 'id="usage"' not in page
    assert 'href="/ui/tokens?lane=zai">Use report window' in page
    fragment = await (await client.get("/ui/usage" + QUERY, headers=HX)).text()
    assert "unavailable" in fragment and "<table" not in fragment


def test_nav_wraps_and_form_reflows_at_narrow_and_wide_sizes():
    """Check authored CSS track geometry, not a browser or text-layout measurement."""
    css = (routes._STATIC / "style.css").read_text()
    assert re.search(r"\.site-nav \{[^}]*flex-wrap: wrap", css)
    assert ":is(.site-nav, .investigation) :focus-visible" in css
    form = re.search(r"\.investigation form \{([^}]*)}", css)[1]
    assert "display: grid" in form
    root = float(re.search(r"html \{ font-size: ([\d.]+)px", css)[1])
    gap = root * float(re.search(r"gap: ([\d.]+)rem", form)[1])
    cap = root * float(re.search(r"max-width: ([\d.]+)rem", form)[1])
    track = re.search(r"auto-fit, minmax\(min\(100%, ([\d.]+)rem\), 1fr\)", form)
    minimum = root * float(track[1])
    for width, count in ((320, 1), (390, 1), (1366, 4), (2560, 4)):
        available = min(width - 2 * max(root, 0.026 * width), cap)
        assert min(4, int((available + gap) / (minimum + gap))) == count
        assert count * minimum + (count - 1) * gap <= available
