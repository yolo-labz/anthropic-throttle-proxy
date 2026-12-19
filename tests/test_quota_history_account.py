"""Account binding for the quota forecast: the gateway's own registry, nothing else.

``accounts.bearer_labels`` (configured ``THROTTLE_ACCOUNT_CRED_PATHS`` labels, only
for an id claimed by exactly one label) decides whether the series is a stable
account. Every other case stays ``source_local``, i.e. "account scope unbound".
No credential file is read here: the registry snapshot is stubbed.
"""

import pytest
import quota_meter_fixture as fx
from quota_meter_fixture import now_after, rising, served_forecast, served_page, write

from anthropic_throttle_proxy import accounts, config
from anthropic_throttle_proxy.metrics import M_OBSERVATORY_PROVIDER_ERRORS
from anthropic_throttle_proxy.ui import observatory_quota_inputs as quota
from anthropic_throttle_proxy.ui.observatory_forecast import estimate_exhaustion

isolated = fx.isolated  # autouse fixture shared with the served tests

PATH = "/secret/creds/gmail.json"


def registry(monkeypatch, *entries):
    """Stub the configured-account snapshot: (label, bearer_id) pairs."""
    rows = [
        {"label": label, "path": PATH, "bearer_id": bid, "expires_at": None, "error": None}
        for label, bid in entries
    ]
    monkeypatch.setattr(accounts, "account_snapshot", lambda: rows)


def provider(tmp_path, rows, **kw):
    path = tmp_path / "quota-meter.jsonl"
    write(path, rows)
    return quota.QuotaHistoryProvider(clock=lambda: now_after(rows), path=path, **kw)


def forecast(pv):
    history, freshness, policy = pv.read()
    return history, estimate_exhaustion(history, freshness=freshness, policy=policy)


def errors():
    return M_OBSERVATORY_PROVIDER_ERRORS.labels(provider="quota_account")._value.get()


def test_mapped_label_gives_a_stable_scope_and_an_estimate(tmp_path, monkeypatch):
    registry(monkeypatch, ("gmail", "b1"))
    history, result = forecast(provider(tmp_path, rising(130, base=0.10)))
    scopes = {tuple(s["snapshot"]["account_scope"].items()) for s in history["value"]}
    assert scopes == {
        (
            ("kind", "stable"),
            ("namespace", "throttler-gateway-accounts"),
            ("account_key", "gmail"),
        )
    }
    scope = history["evidence"].scope
    assert scope.identity_namespace == "throttler-gateway-accounts"
    assert dict(scope.filters) == {"account": "gmail"}
    assert result.state == "estimated", result.reason
    assert 2800 < result.estimate.eta_after_observation_s < 3400


async def test_served_page_shows_the_estimate_for_a_configured_account(tmp_path, monkeypatch):
    registry(monkeypatch, ("gmail", "b1"))
    rows = rising(130, base=0.10)
    write(tmp_path / "m.jsonl", rows)
    page = await served_page(tmp_path / "m.jsonl", now=now_after(rows), account=None)
    assert "Estimated seconds to exhaustion after observation:" in page
    assert "account scope unbound" not in page
    assert PATH not in page and "/secret" not in page


async def test_served_page_keeps_the_projectors_other_reasons_for_a_mapped_account(
    tmp_path, monkeypatch
):
    registry(monkeypatch, ("gmail", "b1"))
    rows = rising(40, base=0.10)
    write(tmp_path / "m.jsonl", rows)
    section = await served_forecast(tmp_path / "m.jsonl", now=now_after(rows), account=None)
    assert "Unavailable: insufficient fit span." in section


def assert_unbound(pv):
    history, result = forecast(pv)
    assert history["status"] == "observed"
    assert history["value"][0]["snapshot"]["account_scope"]["kind"] == "source_local"
    assert (result.state, result.reason) == ("unknown", "account_scope_unbound")


@pytest.mark.parametrize(
    "entries",
    [
        [("gmail", "someone-else")],
        [("gmail", "b1"), ("work", "b1")],
        [("a b@c", "b1")],
        [],
    ],
    ids=["unmapped-bearer", "two-labels-one-bearer", "unsafe-alias", "empty-snapshot"],
)
def test_unmapped_or_ambiguous_stays_source_local_and_unbound(tmp_path, monkeypatch, entries):
    registry(monkeypatch, *entries)
    assert_unbound(provider(tmp_path, rising(130, base=0.10)))


def test_unset_credential_paths_as_on_the_central_tier_stay_unbound(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ACCOUNT_CRED_PATHS", "")
    assert_unbound(provider(tmp_path, rising(130, base=0.10)))


def test_lookup_that_raises_stays_unbound_and_is_counted(tmp_path):
    def broken(_bearer):
        raise OSError("registry unreadable")

    before = errors()
    pv = provider(tmp_path, rising(130, base=0.10), account=quota.registry_account(broken))
    assert_unbound(pv)
    assert errors() > before


async def test_served_page_survives_a_raising_lookup(tmp_path, monkeypatch):
    def broken():
        raise OSError("registry unreadable")

    monkeypatch.setattr(accounts, "account_snapshot", broken)
    rows = rising(130, base=0.10)
    write(tmp_path / "m.jsonl", rows)
    before = errors()
    section = await served_forecast(tmp_path / "m.jsonl", now=now_after(rows), account=None)
    assert "Unavailable: account scope unbound." in section
    assert errors() > before


def test_binding_is_resolved_now_not_cached_with_the_meter_file(tmp_path, monkeypatch):
    registry(monkeypatch, ("gmail", "b1"))
    pv = provider(tmp_path, rising(130, base=0.10))
    assert forecast(pv)[1].state == "estimated"
    registry(monkeypatch, ("gmail", "rotated-token"))
    assert forecast(pv)[1].reason == "account_scope_unbound"
    registry(monkeypatch, ("gmail", "b1"))
    assert forecast(pv)[1].state == "estimated"


def test_evidence_digest_inputs_carry_no_credential_material(tmp_path, monkeypatch):
    registry(monkeypatch, ("gmail", "b1"))
    seen = []
    real = quota.attestation_fields
    monkeypatch.setattr(quota, "attestation_fields", lambda *a: seen.append(real(*a)) or seen[-1])
    history, _ = forecast(provider(tmp_path, rising(130, base=0.10)))
    (fields,) = seen
    assert set(fields) == {
        "max_gap_s",
        "lookback_s",
        "bearer_sha256",
        "reset_7d",
        "run",
        "kept",
        "account",
    }
    assert fields["account"] == {
        "kind": "stable",
        "namespace": "throttler-gateway-accounts",
        "account_key": "gmail",
    }
    assert len(fields["bearer_sha256"]) == 64
    text = repr(fields) + repr(history["evidence"])
    for forbidden in (PATH, "/secret", "@", "token", "Bearer", ".json"):
        assert forbidden not in text
