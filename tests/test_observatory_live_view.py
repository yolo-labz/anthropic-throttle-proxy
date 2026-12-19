"""Render only already-normalized, synthetic live v1 observations."""

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, StrictUndefined
from markupsafe import Markup

from anthropic_throttle_proxy import usage_summary
from anthropic_throttle_proxy.ui.observatory_live_freshness import (
    live_feed_freshness,
    prompt_cache_freshness,
    subscription_freshness,
    summary_freshness,
)
from anthropic_throttle_proxy.ui.observatory_live_view import build_live_panel

NOW = 1_790_000_000
VERSION = "observatory-live-v1"
TEMPLATES = Path(__file__).parents[1] / "src/anthropic_throttle_proxy/ui/templates"


def envelope(**sections):
    return {"version": VERSION, "observed_at": NOW, "source_key": "live", **sections}


def gauge(**changes):
    return {
        "key": "inflight",
        "label": "In-flight requests",
        "value": "0",
        "unit": "requests",
        "kind": "gauge",
        "scope": {},
        "status": "measured",
        "observed_at": NOW,
        "source_key": "process",
        "reason": None,
    } | changes


def render(data, *, context=None, includes=None, **options):
    view = build_live_panel(data, now=NOW, **options)
    env = Environment(
        loader=ChoiceLoader([DictLoader(includes or {}), FileSystemLoader(TEMPLATES)]),
        undefined=StrictUndefined,
        autoescape=True,
    )
    return env.get_template("partials/observatory_live_panel.html").render(
        live_panel=view, **(context or {})
    )


def words(html):
    return " ".join(re.sub(r"<[^>]*>", " ", html).split())


def subscription(**changes):
    return {
        "key": "account-a:5h",
        "label": "Short window",
        "scope": {"provider": "test-provider", "account": "A", "window": "5h"},
        "unit": "requests",
        "used": None,
        "limit": None,
        "remaining": None,
        "used_percent": "7.2500",
        "reset_at": NOW + 125,
        "observed_at": NOW - 8,
        "status": "measured",
        "source_key": "account-feed",
        "reason": None,
    } | changes


def test_one_panel_has_current_readings_before_missing_sections_and_exact_values():
    html = render(envelope(gauges=[gauge()], cache=[gauge(value=None, status="unknown")]))
    captions = ["Current activity", "Subscription capacity", "Prompt-cache usage", "Live history"]
    assert [html.index(f">{title}</h3>") for title in captions] == sorted(
        html.index(f">{title}</h3>") for title in captions
    )
    assert 'href="#ob-live-exact"' in html
    assert 'id="ob-live-exact"' in html
    assert "0 requests" in words(html)
    assert "No subscription observations were supplied." in html
    assert "No process time series were supplied." in html


def test_missing_and_frozen_do_not_render_live_values():
    assert "Live observations unavailable" in render(None)
    assert "Live observations unavailable" in render(envelope(version="different"))
    assert not render(envelope(gauges=[gauge()]), frozen=True).strip()


def test_measured_subscriptions_lead_keep_windows_separate_and_retain_exact_values():
    html = render(
        envelope(
            gauges=[gauge()],
            subscriptions=[
                subscription(),
                subscription(
                    key="account-a:7d",
                    label="Long window",
                    used_percent="0",
                    scope={"provider": "test-provider", "account": "A", "window": "7d"},
                    reset_at=NOW + 3610,
                ),
                subscription(
                    key="account-b:5h",
                    label="Other account",
                    used_percent="11",
                    scope={"provider": "test-provider", "account": "B", "window": "5h"},
                    reset_at=NOW + 1200,
                ),
            ],
        )
    )
    text = words(html)
    assert text.index("Subscription capacity") < text.index("Current activity")
    assert text.count("No narrower scope supplied") == 2  # activity readout and exact row
    assert "account: A" in text and "account: B" in text
    assert len(re.findall(r"<meter\b", html)) == 3
    assert re.findall(r'data-observatory-reset-at="(\d+)"', html) == [
        str(NOW + 125),
        str(NOW + 3610),
        str(NOW + 1200),
    ]
    assert "2 min 05 s" in text and "1 h 00 min" in text
    assert 'value="7.2500"' in html and 'value="0"' in html
    assert "Short window provider: test-provider · account: A · window: 5h" in text
    assert "Unknown Unknown Unknown 7.2500 %" in text


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"reset_at": NOW}, "Reset pending a new observation"),
        ({"status": "stale", "reason": "Retained account reading"}, "Retained account reading"),
        ({"status": "held", "reason": "Intentionally held"}, "Intentionally held"),
        ({"used_percent": "NaN", "reset_at": None}, "Utilization was not supplied"),
    ],
)
def test_stale_expired_or_missing_window_never_claims_fresh_allowance(changes, message):
    html = render(
        envelope(
            subscriptions=[subscription(**changes)],
            freshness={
                "account-feed": "measured",  # A fresh report is not a fresh account sample.
            },
        )
    )
    assert message in html
    assert "<meter" not in html
    assert "data-observatory-reset-at=" not in html
    if changes.get("status") == "held":
        assert "7.2500" not in html


def test_reset_epoch_is_not_guessed_for_rolling_or_amount_only_allowances():
    html = render(
        envelope(
            subscriptions=[
                subscription(used="4", limit="20", used_percent=None, reset_at=None),
            ]
        )
    )
    text = words(html)
    assert "4 requests" in text and "20 requests" in text
    assert "Recorded reset: Not supplied" in text
    assert "<meter" not in html
    assert "data-observatory-reset-at=" not in html


def test_stale_source_clock_does_not_invent_provider_cache_expiry_or_mask_tokens():
    cache = gauge(label="Cache read", value="471", unit="tokens", source_key="process")
    detail = {
        "kind": "usage_summary",
        "source_key": "summary",
        "as_of": NOW - 5000,
        "age_s": "5000",
        "status": "stale",
        "reason": "Summary is older than policy.",
        "policy": {"warn_s": "3900", "critical_s": "86400"},
    }
    not_expiry = {
        "kind": "prompt_cache_accounting",
        "source_key": "process",
        "status": "unavailable",
        "reason": "Token accounting does not report provider prompt-cache expiry.",
    }
    html = render(envelope(cache=[cache], freshness={"summary": detail, "process": not_expiry}))
    text = words(html)
    assert "Cache read 471 tokens Measured" in text
    assert "Usage summary · summary Stale" in text
    assert "Source age: 5000 s at snapshot Target: 3900 s Warning threshold: 3900 s" in text
    assert "Provider prompt-cache expiry · process Unavailable" in text


def test_source_freshness_renders_explicit_target_next_to_source_age():
    clock = datetime.fromtimestamp(NOW, UTC)
    summary = usage_summary.Summary(clock, clock, clock, 1, 0)
    html = render(
        envelope(
            freshness={
                "gateway-process": live_feed_freshness(
                    source_key="gateway-process", observed_at=NOW, now=NOW, max_age_s=30
                ),
                "usage-summary": summary_freshness(summary, source_key="usage-summary", now=NOW),
                "oauth-endpoint:account:5h": subscription_freshness(
                    source_key="oauth-endpoint:account:5h",
                    observed_at=NOW,
                    reset_at=NOW + 60,
                    now=NOW,
                    cache_kind="oauth_endpoint",
                ),
                "provider-prompt-cache-expiry": prompt_cache_freshness(
                    source_key="provider-prompt-cache-expiry"
                ),
            }
        )
    )
    text = words(html)
    assert "Source age: 0 s at snapshot Target: 30 s" in text
    assert "Source age: 0 s at snapshot Target: 3900 s" in text
    assert "Source age: 0 s at snapshot Target: 90 s" in text
    assert "Provider prompt-cache expiry · provider-prompt-cache-expiry Unavailable" in text
    assert text.count("Target:") == 3


def test_live_feed_can_mark_its_current_readings_stale_but_cannot_restore_missing_rows():
    html = render(
        envelope(
            gauges=[gauge(value="7"), gauge(key="absent", status="unknown", value="4917")],
            freshness={"process": "stale"},
        )
    )
    assert "7 requests Stale" in words(html)
    assert "4917" not in html


def test_exact_history_keeps_gaps_scope_and_zero_without_reordering():
    series = {
        "key": "queue",
        "label": "Local queue",
        "unit": "requests",
        "source_key": "process",
        "scope": {},
        "points": [
            {"ts": NOW - 20, "value": "0", "status": "measured", "reason": None},
            {"ts": NOW - 10, "value": None, "status": "unknown", "reason": "Process restarted"},
            {"ts": NOW, "value": "2", "status": "measured", "reason": None},
        ],
    }
    html = render(envelope(history=[series]), instance_id="side-live")
    text = words(html)
    assert 'href="#side-live-history-exact"' in html
    assert 'id="side-live-history-exact" tabindex="-1"' in html
    assert text.index("0 requests Measured") < text.index("Unknown Unknown · Process restarted")
    assert text.index("Process restarted") < text.index("2 requests Measured")


def test_owner_partials_render_once_in_context_with_independent_exact_fallback():
    sections = {
        "gauges": ("live_gauges", "gauges"),
        "subscriptions": ("subscription_cards", "subscriptions"),
        "timeline": ("live_timeline", "timeline"),
        "latency": ("live_latency", "latency"),
    }
    html = render(
        envelope(subscriptions=[subscription()]),
        context={variable: content for variable, content in sections.values()},
        includes={
            f"partials/observatory_live_{name}.html": "<p>{{ " + pair[0] + " }}</p>"
            for name, pair in sections.items()
        },
    )
    for _, marker in sections.values():
        assert html.count(f"<p>{marker}</p>") == 1
    assert "Exact subscription observations" in html
    assert 'href="#ob-live-history"' in html
    assert "No process time series were supplied" not in html


def test_dom_opt_in_only_for_explicit_exact_current_endpoint_and_bound_rows():
    endpoint = "live_endpoint"
    allowed = {endpoint: "/ui/observatory/live"}
    fixture = envelope(gauges=[gauge()], subscriptions=[subscription()])
    html = render(fixture, context=allowed)
    assert 'data-observatory-live-mode="live"' in html
    assert 'data-observatory-live-endpoint="/ui/observatory/live"' in html
    assert 'data-observatory-live-section="gauges" data-observatory-live-key="inflight"' in html
    assert 'data-observatory-live-field="value">0</span>' in html
    assert 'data-observatory-live-state="measured"' in html
    assert html.count('data-observatory-live-status role="status"') == 1
    assert len(re.findall(r'(?<![-\w])id="([^" ]+)"', html)) == len(
        set(re.findall(r'(?<![-\w])id="([^" ]+)"', html))
    )
    assert not render(fixture, context=allowed, frozen=True).strip()
    assert "data-observatory-live-endpoint=" not in render(None, context=allowed)
    for path in (
        "https://elsewhere.invalid/ui/observatory/live",
        "/ui/observatory/live?mode=frozen",
    ):
        assert "data-observatory-live-mode=" not in render(fixture, context={endpoint: path})


def test_opaque_source_text_is_escaped_and_fragment_ids_are_not_input_strings():
    dangerous_label = Markup('<em class="should-escape">alpha</em>')
    html = render(
        envelope(gauges=[gauge(label=dangerous_label, key='x" y="z')]),
        context={"live_endpoint": "/ui/observatory/live"},
    )
    assert "<em" not in html and "&lt;em" in html
    assert "&quot;" in html or "&#34;" in html
    with pytest.raises(ValueError, match="instance ID"):
        render(envelope(), instance_id='x" y="z')
