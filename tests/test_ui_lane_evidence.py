"""Exercise the real overview and poll templates. No browser or provider needed."""

import asyncio
import re
import shutil
import subprocess
from html import unescape
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from anthropic_throttle_proxy.ui import routes


@pytest.fixture
def render(monkeypatch):
    rows = [
        {
            "family": "anthropic",
            "id": "A",
            "status": "ok",
            "meters": [{"label": "7d", "pct": 57.5}],
        },
        {
            "family": "anthropic",
            "id": "B",
            "status": "exhausted",
            "meters": [{"label": "5h", "pct": 100}],
        },
        {"id": "?", "identity": "Offline", "status": "refused", "detail": "No response"},
        {"id": "?", "identity": 'Silent <b>"&', "status": "unknown", "detail": "<em>Late</em>"},
    ]

    request_at = 1_798_342_094.28919  # 00:28:14 BRT
    monkeypatch.setattr(routes, "time", SimpleNamespace(time=lambda: request_at))

    async def view(*, overview_at):
        assert overview_at == request_at
        return {"subscriptions": rows, "upstream": "https://not-the-meter.invalid"}

    monkeypatch.setattr(routes, "_collect_view", view)
    monkeypatch.setattr(routes._usage, "summary_path", lambda: None)
    app = web.Application()
    routes.attach_ui(app)

    async def page(*, poll=False):
        path, handler = (
            ("/ui/overview", routes.overview_partial) if poll else ("/ui", routes.overview)
        )
        return (await handler(make_mocked_request("GET", path, app=app))).text

    return page, rows


def _attr(tag, name):
    match = re.search(rf'\s{re.escape(name)}="([^"]*)"', tag)
    assert match, name
    return unescape(match[1])


def _drawers(html):
    ids = re.findall(r'\sid="([^"]+)"', html)
    assert len(ids) == len(set(ids))
    triggers = re.findall(r"<button [^>]*commandfor=[^>]*>.*?</button>", html, re.S)
    dialogs = re.findall(r"<dialog [^>]*>.*?</dialog>", html, re.S)
    targets = {_attr(dialog, "id"): dialog for dialog in dialogs}
    assert len(triggers) == len(targets)
    result = {}
    for trigger in triggers:
        assert _attr(trigger, "id")
        assert _attr(trigger, "command") == "show-modal"
        assert _attr(trigger, "aria-haspopup") == "dialog"
        dialog = targets.pop(_attr(trigger, "commandfor"))
        label = _attr(dialog, "aria-labelledby")
        name = _attr(trigger, "aria-label")
        assert f'<h2 id="{label}">{name}</h2>' in unescape(dialog)
        assert 'closedby="closerequest"' in dialog
        assert re.search(
            r'<form method="dialog">\s*<button[^>]*autofocus[^>]*>Close</button>', dialog
        )
        assert 'tabindex="0"' in dialog
        result[name] = dialog
    return result


@pytest.mark.parametrize("poll", [False, True])
async def test_each_lane_gets_its_own_named_modal_and_clock(render, poll):
    page, _ = render
    html = await page(poll=poll)
    drawers = _drawers(html)
    assert set(drawers) == {
        "Evidence for Claude · A",
        "Evidence for Claude · B",
        "Evidence for Offline",
        'Evidence for Silent <b>"&',
    }
    a, b = drawers["Evidence for Claude · A"], drawers["Evidence for Claude · B"]
    assert "42.5%" in a and "week" in a and "42.5%" not in b
    assert "0%" in b and "5 hours" in b
    assert "No response" in drawers["Evidence for Offline"]
    silent = drawers['Evidence for Silent <b>"&']
    assert "No reading" in silent and "&lt;em&gt;Late&lt;/em&gt;" in silent
    assert "<em>Late</em>" not in html
    assert "Remaining</dt><dd>Not reported" in silent and "0%" not in silent
    clock = re.search(r"live · (\d\d:\d\d:\d\d)", html)[1]
    assert clock == "00:28:14"
    for dialog in drawers.values():
        assert "This gateway’s subscription overview" in dialog
        assert "not-the-meter" not in dialog
        assert f"Overview generated</dt><dd>{clock} BRT" in dialog
        assert "Meter source</dt><dd>Not reported" in dialog
        assert "Observed at</dt><dd>Not reported" in dialog


async def test_silent_lane_cannot_resurrect_an_untrusted_meter(render):
    page, rows = render
    # The board may still carry the last amount even when it labels the lane "No reading".
    rows[-1]["meters"] = [{"label": "7d", "pct": 25}]
    silent = _drawers(await page())['Evidence for Silent <b>"&']
    assert "No reading" in silent and "75%" not in silent
    assert "Remaining</dt><dd>Not reported" in silent


async def test_one_poll_replaces_only_choices_and_board_not_the_disclosure(render):
    page, rows = render
    html = await page()
    assert html.count('id="lane-evidence"') == 1 and "hx-swap-oob" not in html
    shell, board = html.split("<main", 1)
    assert 'id="lane-options"' in shell and "<button" not in board
    assert html.count("hx-get=") == html.count("<script") == 1
    assert "every 10s [!document.hidden]" in board
    rows.pop(0)
    poll = await page(poll=True)
    assert '<div id="lane-options" hx-swap-oob="innerHTML">' in poll
    assert "<summary" not in poll and "hx-trigger" not in poll
    drawers = _drawers(poll)
    assert "Evidence for Claude · A" not in drawers
    assert "0%" in drawers["Evidence for Claude · B"]
    rows.clear()
    empty = await page(poll=True)
    assert 'id="lane-options"' in empty and "<button" not in empty and "<dialog" not in empty


async def test_modal_fallback_and_poll_race_use_rendered_handlers(render):
    """Execute the actual HTMX handlers, not a second implementation of their logic."""
    page, _ = render
    html = await page()
    node = shutil.which("node")
    assert node, "Node is needed to exercise the non-module handlers"
    handlers = [
        _attr(html, "hx-on:" + key) for key in ("click", ":before-request", ":before-on-load")
    ]
    await asyncio.to_thread(
        subprocess.run,
        [node, "-e", _HARNESS, *handlers],
        check=True,
        timeout=10,
    )


_HARNESS = """
const assert = require('node:assert/strict');
const [click, request, response] = process.argv.slice(1).map(body => new Function('event', body));
const picker = {open: false};
const calls = [];
const modal = {showModal() { calls.push('show'); }};
global.document = {getElementById(id) {
  if (id === 'lane-evidence') return picker;
  assert.equal(id, 'second');
  return modal;
}};
const button = {
  getAttribute(name) { assert.equal(name, 'commandfor'); return 'second'; },
  focus(options) { assert.equal(options.preventScroll, true); calls.push('focus'); },
};
function activate(target) {
  click({target: {closest(selector) {
    assert.equal(selector, 'button[commandfor]');
    return target;
  }}});
}
function cancelled(handler) {
  const event = new Event('htmx', {cancelable: true});
  handler(event);
  return event.defaultPrevented;
}
assert.equal(cancelled(request), false);
picker.open = true;
assert.equal(cancelled(response), true); // poll was already in flight
assert.equal(cancelled(request), true);
activate(null); // Close or summary must not (re)open anything
activate(button);
assert.deepEqual(calls, ['focus', 'show']);
button.commandForElement = modal;
activate(button);
assert.deepEqual(calls, ['focus', 'show', 'focus']); // native command, no second showModal
picker.open = false;
assert.equal(cancelled(request), false);
assert.equal(cancelled(response), false);
"""


def test_mobile_drawer_keeps_close_outside_the_scrollable_evidence():
    css = (Path(routes.__file__).parent / "static/overview.css").read_text()
    assert "width: min(100%, 28rem)" in css and "height: 100dvh" in css
    assert "grid-template-rows: auto minmax(0, 1fr)" in css
    assert re.search(r"\.lane-facts\s*\{[^}]*overflow: auto;", css)
    assert re.search(r"\.lane-drawer::backdrop\s*\{[^}]*overscroll-behavior: contain;", css)
    assert "min-height: 44px" in css and "overflow-wrap: anywhere" in css
