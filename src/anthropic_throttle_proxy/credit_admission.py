"""Compose the existing durable credit ledger with the app-owned attempt permit.

No alternate sender, key loader, default grant initialization or provider probe.
This is an injectable source candidate. A production lifecycle must supply an
independently verified grant/key/rate binding; mere presence of a JSON wallet
observation is not such a binding.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from . import credit_cycle
from .credit_quote import AttestedRate, MoneyQuote, digest, identity, quote


@dataclass(frozen=True)
class VerifiedGrantScope:
    credential_source: str
    endpoint: str
    account: str
    workspace: str
    grant: str
    wallet_receipt_sha256: str
    credential_binding_receipt_sha256: str
    expires_at: int
    credential_sha256: str | None = None
    api_version: str | None = None
    authority_valid_until: int | None = None
    authorized_cap_micros: int | None = None

    def __post_init__(self):
        if (
            not all(
                identity(v)
                for v in (self.credential_source, self.account, self.workspace, self.grant)
            )
            or self.endpoint != "https://api.anthropic.com"
            or not digest(self.wallet_receipt_sha256)
            or not digest(self.credential_binding_receipt_sha256)
            or type(self.expires_at) is not int
            or self.expires_at <= 0
            or (
                self.authority_valid_until is not None
                and (
                    type(self.authority_valid_until) is not int
                    or not 0 < self.authority_valid_until <= self.expires_at
                )
            )
            or (
                self.authorized_cap_micros is not None
                and (
                    type(self.authorized_cap_micros) is not int
                    or not 0 < self.authorized_cap_micros <= credit_cycle.MAX_USD_MICROS
                )
            )
            or (
                (self.credential_sha256 is not None or self.api_version is not None)
                and (not digest(self.credential_sha256) or not identity(self.api_version))
            )
        ):
            raise credit_cycle.CreditRefusal("invalid explicit grant binding")


class MonetaryPermit:
    def __init__(self, attempt: str, quoted: MoneyQuote, expires_at: int, clock):
        self.attempt = attempt
        self.quote = quoted
        self.expires_at = min(expires_at, quoted.valid_until)
        self._clock = clock
        self._active = True
        self._sent = False

    def handoff(self):
        if not self._active or self._sent:
            raise credit_cycle.CreditRefusal("monetary permit already consumed")
        if self._clock() >= self.expires_at:
            raise credit_cycle.CreditRefusal("monetary permit expired")
        # The durable reservation already exists. Mark conservatively before
        # any transport/other permit action. Never infer success from this.
        self._sent = True


class GrantAdmission:
    """One configured credit scope; the underlying ledger is never auto-created."""

    def __init__(
        self, path: Path, scope: VerifiedGrantScope, rates: tuple[AttestedRate, ...], *, clock=None
    ):
        if not isinstance(scope, VerifiedGrantScope):
            raise credit_cycle.CreditRefusal("explicit grant scope required")
        if not isinstance(path, Path) or not path.is_absolute():
            raise credit_cycle.CreditRefusal("absolute ledger path required")
        if not rates or any(not isinstance(r, AttestedRate) for r in rates):
            raise credit_cycle.CreditRefusal("attested exact rates required")
        self.path = path
        self.scope = scope
        self.rates = {r.model: r for r in rates}
        if len(self.rates) != len(rates):
            raise credit_cycle.CreditRefusal("duplicate rate attestation")
        self.clock = clock or (lambda: int(time.time()))

    def applies(self, selected):
        return getattr(selected, "credential_source", None) == self.scope.credential_source

    def _prepare(self, selected, body):
        from .credit_quote import _validate_payload

        now = self.clock()
        if (
            not self.applies(selected)
            or getattr(selected, "endpoint", None) != self.scope.endpoint
            or getattr(selected, "topology", None) != "direct"
            or getattr(selected, "internal_probe", None) is not False
            or now
            >= min(self.scope.expires_at, self.scope.authority_valid_until or self.scope.expires_at)
        ):
            raise credit_cycle.CreditRefusal("unbound, indirect, probe or expired grant dispatch")
        payload = _validate_payload(body)
        rate = self.rates.get(payload["model"])
        if rate is None:
            raise credit_cycle.CreditRefusal("unknown exact model")
        return quote(body, rate, now=now), now

    def _reserve(self, attempt, quoted, now):
        # The existing ledger remains the sole authority for grant exposure.
        # Bind the checked wallet receipt and expiry, not just the amount.
        snap = credit_cycle.snapshot(self.path)
        if (
            snap["binding"]
            != {
                "account": self.scope.account,
                "workspace": self.scope.workspace,
                "grant": self.scope.grant,
            }
            or snap["expires_at"] != self.scope.expires_at
        ):
            raise credit_cycle.CreditRefusal("ledger grant identity changed")
        credit_cycle.reserve(
            self.path,
            account=self.scope.account,
            workspace=self.scope.workspace,
            grant=self.scope.grant,
            attempt=attempt,
            upper_bound=quoted.upper_bound_micros,
            now=now,
            expected_receipt=self.scope.wallet_receipt_sha256,
            expected_expiry=self.scope.expires_at,
            expected_cap=self.scope.authorized_cap_micros,
        )

    @asynccontextmanager
    async def reserve(self, selected, body):
        quoted, now = self._prepare(selected, body)
        # Each physical attempt has its own immutable final-body/price binding.
        attempt = (
            "physical:"
            + uuid.uuid4().hex
            + ":"
            + quoted.payload_sha256
            + ":"
            + quoted.rate_evidence_sha256
        )
        # Cancellation during this write may leave a reserved entry. That is
        # intentionally counted as unknown exposure; never retry an ambiguous
        # write or release debt without a completed internal no-send proof.
        await asyncio.to_thread(self._reserve, attempt, quoted, now)
        ticket = MonetaryPermit(
            attempt,
            quoted,
            min(self.scope.expires_at, self.scope.authority_valid_until or self.scope.expires_at),
            self.clock,
        )
        try:
            yield ticket
        finally:
            ticket._active = False
            if not ticket._sent:
                # This context owns the sole handoff marker. It was never
                # consumed, so no downstream transport was authorized.
                proof = hashlib.sha256(("not-handed-off:" + attempt).encode()).hexdigest()
                await asyncio.to_thread(
                    credit_cycle.transition,
                    self.path,
                    attempt=attempt,
                    state="proven_unsent",
                    proof=proof,
                )
            # Sent/ambiguous entries retain their entire upper bound. Only the
            # separate authenticated billing settlement can release it.
