from pathlib import Path

import aiohttp_jinja2
import pytest
from aiohttp import web
from jinja2 import FileSystemLoader, StrictUndefined

from anthropic_throttle_proxy.ui.observatory_live_subscription_view import subscription_cards

_TEMPLATES = Path(__file__).resolve().parents[1] / "src/anthropic_throttle_proxy/ui/templates"
NOW = 1_800_000_000


@pytest.fixture
def render():
    env = aiohttp_jinja2.setup(
        web.Application(), loader=FileSystemLoader(_TEMPLATES), undefined=StrictUndefined
    )
    return env.get_template("partials/observatory_live_subscriptions.html").render


def _window(**changes):
    return {
        "key": "synthetic-window",
        "label": "Short window",
        "scope": {"provider": "Example Cloud", "account": "Account A", "window": "5h"},
        "unit": "percent",
        "used": None,
        "limit": None,
        "remaining": None,
        "used_percent": "42.25",
        "reset_at": NOW + 3665,
        "observed_at": NOW - 20,
        "source_key": "synthetic-source",
        "status": "measured",
        "reason": None,
    } | changes


def test_percent_only_has_native_gauge_exact_text_and_absolute_countdown(render):
    html = render(subscription_cards=subscription_cards([_window()], now=NOW))
    assert 'aria-label="Subscription usage"' in html and "<h2>Subscription usage</h2>" in html
    assert "Example Cloud" in html and "Account A" in html and "5h" in html
    assert "<meter" in html and 'value="42.25"' in html and "42.25%" in html
    assert '<th scope="row">Limit</th>' in html and "Unknown" in html
    assert "1h 1m 5s" in html and "<time datetime=" in html and "UTC" in html
    assert "100 percent" not in html and "57.75" not in html
    assert "style=" not in html and "<script" not in html and "aria-live" not in html


@pytest.mark.parametrize("status", ["unknown", "held", "unavailable", "error"])
def test_unavailable_states_never_keep_observed_amount_or_reset(render, status):
    html = render(
        subscription_cards=subscription_cards(
            [_window(status=status, reason="Source unavailable")], now=NOW
        )
    )
    assert f"<strong>{status.capitalize()}.</strong>" in html
    assert "Source unavailable" in html
    assert "<meter" not in html and "42.25" not in html and "reported reset" not in html


def test_reset_boundary_keeps_stale_value_and_waits_for_new_observation(render):
    html = render(subscription_cards=subscription_cards([_window(reset_at=NOW)], now=NOW))
    assert "Stale." in html and "42.25% observed" in html
    assert "Reset pending a new observation" in html and "reported reset <time" in html
    assert "<meter" not in html and "0% observed" not in html


def test_stale_future_reset_is_a_labeled_history_not_a_countdown(render):
    html = render(
        subscription_cards=subscription_cards(
            [_window(status="stale", reason="Cache aged")], now=NOW
        )
    )
    assert "Last reported values; not current." in html and "Cache aged" in html
    assert "Countdown unavailable from stale observation" in html and "reported reset <time" in html
    assert "1h 1m 5s" not in html and "42.25% observed" in html


def test_source_count_keeps_exact_unit_and_does_not_derive_missing_remaining(render):
    window = _window(
        unit="requests", used="0", limit="9007199254740993", used_percent=None, reset_at=None
    )
    html = render(subscription_cards=subscription_cards([window], now=NOW))
    assert ">0 requests</td>" in html and "9007199254740993 requests" in html
    assert '<th scope="row">Remaining</th><td>Unknown</td>' in html
    assert '<th scope="row">Reset countdown</th><td>Unknown</td>' in html
    assert "<meter" not in html


def test_three_cached_meters_stay_separate_with_source_bound_paid_eligibility(render):
    # Shape-only fixtures matching the pinned primary report; not a runtime replay.
    paid = _window(key="test-a", label="Codex A", used_percent="90", reset_at=None)
    free = _window(
        key="test-c",
        label="Codex C",
        used_percent="0",
        reset_at=None,
        scope={"provider": "Codex", "account": "C", "meter": "window-1"},
    )
    copilot = _window(
        key="test-copilot",
        label="Copilot premium",
        used_percent="7",
        reset_at=None,
        scope={"provider": "Copilot", "meter": "premium"},
        source_key="another-source",
    )
    metadata = {
        ("synthetic-source", "test-a"): {"paid_eligible": True},
        ("synthetic-source", "test-c"): {"paid_eligible": False, "plan": "Free"},
        ("wrong-source", "test-copilot"): {"paid_eligible": True},
    }
    html = render(
        subscription_cards=subscription_cards([paid, free, copilot], now=NOW, eligibility=metadata)
    )
    assert html.count("<article") == 3 and html.count("<meter") == 3
    assert all(f'value="{n}"' in html for n in ("90", "0", "7"))
    assert html.count('<th scope="row">Reset countdown</th><td>Unknown</td>') == 3
    assert "Eligible for paid routing; this observation is for this window only." in html
    assert "<strong>Plan:</strong> Free." in html and "observed usage is not paid headroom." in html
    assert "Unknown; observed usage does not establish eligibility." in html
    assert "<strong>Account:</strong> Unknown" in html


def _measured_delta(older, newer):
    assert older["observed_at"] < newer["observed_at"]
    return {"delta": {"status": "measured", "value": "2.25", "unit": "percentage_points"}}


def test_renders_only_the_n09_approved_delta_and_two_source_timestamps(render):
    older, newer = _window(observed_at=NOW - 90, used_percent="40"), _window()
    cards = subscription_cards([newer], now=NOW, previous=[older], details_for=_measured_delta)
    html = render(subscription_cards=cards)
    assert "+2.25 percentage points from <time" in html and "</time> to <time" in html
    assert "Source-relative usage delta" in html
    assert subscription_cards([newer], now=NOW, previous=[older])[0]["delta"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"source_key": "other"},
        {"unit": "requests"},
        {"scope": {"provider": "Example Cloud", "account": "other", "window": "5h"}},
        {"scope": {"provider": "Example Cloud", "account": "Account A", "window": "7d"}},
    ],
)
def test_never_passes_an_incompatible_series_to_delta_adapter(changes):
    def forbidden(*_):
        pytest.fail("incompatible scopes must not be paired")

    [card] = subscription_cards(
        [_window()], now=NOW, previous=[_window(**changes)], details_for=forbidden
    )
    assert card["delta"] is None


@pytest.mark.parametrize(
    "claimed",
    [
        {"status": "stale", "value": "2", "unit": "percentage_points"},
        {"status": "measured", "value": "2", "unit": "tokens"},
        {"status": "measured", "value": "NaN", "unit": "percentage_points"},
    ],
)
def test_unusable_delta_stays_unknown(claimed):
    [card] = subscription_cards(
        [_window()],
        now=NOW,
        previous=[_window(observed_at=NOW - 90)],
        details_for=lambda *_: {"delta": claimed},
    )
    assert card["delta"] is None


def test_input_text_escapes_with_default_parent_environment_and_no_inline_ui(render):
    window = _window(label="<img>", scope={"account": "<account>"}, reason="<script>bad</script>")
    html = render(subscription_cards=subscription_cards([window], now=NOW))
    assert "&lt;img&gt;" in html and "&lt;account&gt;" in html and "&lt;script&gt;" in html
    assert "<script" not in html and "<img" not in html and " style=" not in html
    assert "<a " not in html and "href=" not in html


def test_empty_state_has_text_without_a_meter_or_a_placeholder_table(render):
    html = render(subscription_cards=subscription_cards([], now=NOW))
    assert "No subscription window observations" in html
    assert "<meter" not in html and "<table" not in html


def test_live_dom_contract_uses_leaf_fields_without_mutating_exact_snapshot(render):
    html = render(subscription_cards=subscription_cards([_window()], now=NOW, live_bindings=True))
    assert 'data-observatory-live-section="subscriptions"' in html
    assert 'data-observatory-live-key="synthetic-window"' in html
    assert 'data-observatory-live-field="used_percent">42.25</span>%' in html
    assert f'data-observatory-reset-at="{NOW + 3665}"' in html
    assert "exact values from the server observation" in html
    assert "<meter" not in html  # v1 only repaints leaf text, not native meter values.
    assert html.count('data-observatory-live-field="used_percent"') == 1
    assert "42.25% observed" in html


@pytest.mark.parametrize("changes", [{"reset_at": None}, {"status": "stale"}, {"status": "held"}])
def test_live_dom_never_offers_missing_or_unusable_reset_epoch(render, changes):
    html = render(
        subscription_cards=subscription_cards([_window(**changes)], now=NOW, live_bindings=True)
    )
    assert "data-observatory-reset-at=" not in html


def test_read_only_default_never_exposes_live_record_bindings(render):
    html = render(subscription_cards=subscription_cards([_window()], now=NOW))
    assert "data-observatory-live-" not in html and "data-observatory-reset-at" not in html


def test_dom_key_collision_keeps_both_scoped_rows_ssr_only(render):
    left = _window(label="Separate A")
    right = _window(label="Separate B", source_key="second-source", used_percent="15")
    html = render(subscription_cards=subscription_cards([left, right], now=NOW, live_bindings=True))
    assert "Separate A" in html and "Separate B" in html
    assert "42.25% observed" in html and "15% observed" in html
    assert "data-observatory-live-key=" not in html


def test_calendar_only_reset_never_becomes_an_instant(render):
    row = _window(reset_at=None, used_percent="7", unit="copilot:premium", limit="200")
    key = (row["source_key"], row["key"])
    html = render(
        subscription_cards=subscription_cards(
            [row],
            now=NOW,
            live_bindings=True,
            eligibility={key: {"reset_date": "2026-12-01"}},
        )
    )
    assert '<time datetime="2026-12-01">01/12/2026</time>' in html
    assert "exact time unknown; no countdown" in html
    assert "data-observatory-reset-at=" not in html and "200 copilot:premium" in html
    assert "20s ago at render" in html


def test_legacy_n08_free_exclusion_is_not_overridden(render):
    row = _window(
        used_percent="0",
        eligibility={"paid_routing": "excluded"},
        scope={"provider": "codex", "window": "primary:43200m", "lane": "test-free"},
    )
    key = (row["source_key"], row["key"])
    cards = subscription_cards(
        [row], now=NOW, eligibility={key: {"paid_routing": "eligible", "plan": "Free"}}
    )
    html = render(subscription_cards=cards)
    assert "primary:43200m" in html and "observed usage is not paid headroom" in html
    assert "Eligible for paid routing" not in html and "0% observed" in html
