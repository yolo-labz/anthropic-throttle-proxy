"""Pure v1 gauge projection and SSR, using synthetic source-shaped observations."""

from html.parser import HTMLParser
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from anthropic_throttle_proxy.ui.observatory_live_gauges import build_live_gauges

_NOW = 1795888800


def _envelope(**sections):
    return {"version": "observatory-live-v1", "observed_at": _NOW, **sections}


def _reading(label, value, unit, *, section="gauge", **fields):
    return dict(
        key=label,
        label=label,
        value=value,
        unit=unit,
        kind=section,
        scope={},
        source_key="process-fixture",
        status="measured",
        reason=None,
        observed_at=_NOW,
        **fields,
    )


def _subscription(label, unit, **fields):
    return (
        dict(
            key=label,
            label=label,
            unit=unit,
            used=None,
            limit=None,
            remaining=None,
            used_percent=None,
            reset_at=None,
            scope={"account": "fixture-a", "window": "5h"},
            source_key="authorized-fixture",
            status="measured",
            reason=None,
            observed_at=_NOW,
        )
        | fields
    )


class _DOM(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.meters = []
        self.tags = []
        self.text = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        if tag == "meter":
            self.meters.append(dict(attrs))

    def handle_data(self, data):
        self.text.append(data.strip())

    @property
    def prose(self):
        return " ".join(" ".join(self.text).split())


def _render(payload):
    root = Path(__file__).resolve().parents[1] / "src/anthropic_throttle_proxy/ui/templates"
    env = Environment(loader=FileSystemLoader(root), autoescape=select_autoescape())
    html = env.get_template("partials/observatory_live_gauges.html").render(
        live_gauges=build_live_gauges(payload)
    )
    return html, _DOM(html)


def test_exact_current_usage_inflight_and_rates_take_no_artificial_denominator():
    _, dom = _render(
        _envelope(
            gauges=[
                _reading("In flight", "0", "concurrency"),
                _reading("Queue", "2", "requests"),
                _reading("Seen today", "1000", "tokens"),
            ],
            rates=[
                _reading("Token rate", "1.125", "tokens/sec", section="rate"),
                _reading("Request rate", "2.5", "requests/sec", section="rate"),
            ],
        )
    )
    assert not dom.meters
    for exact in (
        "0 concurrent requests",
        "2 requests",
        "1000 tokens",
        "1.125 tokens/sec",
        "2.5 requests/sec",
    ):
        assert exact in dom.prose
    assert dom.tags.count("details") == dom.tags.count("summary") == 5


def test_known_percent_and_exact_compatible_limit_have_natively_scaled_meters():
    _, dom = _render(
        _envelope(
            subscriptions=[
                _subscription("Short window", "credits", used="3", limit="8", remaining="5"),
                _subscription(
                    "Long window",
                    "percent",
                    used_percent="0",
                    scope={"lane": "paid", "window": "7d"},
                ),
                _subscription("Unknown limit", "credits", used="50"),
            ]
        )
    )
    assert [(m["value"], m["min"], m["max"]) for m in dom.meters] == [
        ("37.5", "0", "100"),
        ("0", "0", "100"),
    ]
    for mark, label in zip(dom.meters, ("Short window", "Long window"), strict=True):
        assert label in mark["aria-label"]
    assert "37.5%" in dom.prose and "3 credits of 8 credits" in dom.prose
    assert "5 credits" in dom.prose and "50 credits" in dom.prose
    assert "Known limit not supplied" in dom.prose
    assert "window: 5h" in dom.prose and "window: 7d" in dom.prose


@pytest.mark.parametrize("status", ["unknown", "held", "error", "unavailable"])
def test_non_observation_status_never_paints_cached_numeric_payload(status):
    _, dom = _render(
        _envelope(
            subscriptions=[
                _subscription(
                    "Account held",
                    "percent",
                    used_percent="72",
                    reset_at=_NOW + 500,
                    status=status,
                    reason="Source did not admit the observation",
                )
            ]
        )
    )
    assert not dom.meters and "72%" not in dom.prose and "Observed reset" not in dom.prose
    assert "Source did not admit" in dom.prose and status.capitalize() in dom.prose


def test_stale_retains_exact_observed_value_but_never_claims_a_live_reset_or_fresh_gauge():
    _, dom = _render(
        _envelope(
            subscriptions=[
                _subscription(
                    "Previous window",
                    "credits",
                    used="5",
                    limit="8",
                    status="stale",
                    reset_at=_NOW + 500,
                    reason="Cache retained last successful observation",
                ),
                _subscription(
                    "Missing matching observation", "percent", used_percent="91", observed_at=None
                ),
            ]
        )
    )
    assert not dom.meters and "Stale" in dom.prose and "5 credits of 8 credits" in dom.prose
    assert "Last observed reset" in dom.prose and "Reset in" not in dom.prose
    assert "91%" not in dom.prose and "No matching observation timestamp" in dom.prose


def test_actual_reset_epoch_only_and_no_restart_of_elapsed_countdown():
    _, dom = _render(
        _envelope(
            subscriptions=[
                _subscription("Future reset", "percent", used_percent="33", reset_at=_NOW + 3665),
                _subscription("Past reset", "percent", used_percent="10", reset_at=_NOW - 5),
                _subscription("No reset fact", "percent", used_percent="22", reset_at=None),
            ]
        )
    )
    assert "Reset in 1h 1m 5s as of snapshot" in dom.prose
    assert "Reported reset time has passed; awaiting a new observation" in dom.prose
    assert "Reset time unavailable" in dom.prose


def test_never_clamps_over_limit_or_turns_undefined_ratios_into_percent():
    _, dom = _render(
        _envelope(
            subscriptions=[
                _subscription(
                    "Above limit", "credits", used="110", limit="100", used_percent="100"
                ),
                _subscription("No scale", "requests", used="0", limit="0"),
                _subscription("Invalid percent", "percent", used_percent="123"),
            ]
        )
    )
    assert not dom.meters and "110 credits of 100 credits" in dom.prose
    assert "0 requests of 0 requests" in dom.prose and "123%" not in dom.prose


def test_repeating_percentage_is_marked_approximate_and_no_numeric_fact_is_rounded_away():
    _, dom = _render(
        _envelope(
            subscriptions=[_subscription("Fractional credit pool", "credits", used="1", limit="3")]
        )
    )
    assert dom.meters[0]["value"].startswith("33.333333")
    assert "Approximately" in dom.prose and "1 credits of 3 credits" in dom.prose


def test_empty_capacity_and_html_boundaries():
    assert not _render(_envelope())[0].strip()
    assert not _render({"version": "other", "gauges": [_reading("Other", "1", "tokens")]})[
        0
    ].strip()
    reading = _reading('<img src=x onerror="no">', "NaN", "tokens")
    html, dom = _render(_envelope(gauges=[reading]))
    assert "&lt;img" in html and "img" not in dom.tags
    assert "No valid numeric reading" in dom.prose
    _, overflow = _render(_envelope(gauges=[reading] * 300))
    assert "capacity" in overflow.prose and not overflow.meters and "details" not in overflow.tags
