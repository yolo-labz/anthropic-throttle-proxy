"""Candidate credit-grant reservation primitive for metered_spend integration.

No network, implicit initialization, calendar reset, or autonomous dispatch.
All currency values are integer USD millionths, rounded up by the caller
using a verified provider rate card and upper-bound input/output costs.
This is a detached candidate, not the live gateway.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

MAX_BYTES = 4 * 1024 * 1024
MAX_USD_MICROS = 200_000_000
STATES = {"reserved", "unknown", "settled", "proven_unsent"}


class CreditRefusal(RuntimeError):
    pass


def _positive_int(value):
    return type(value) is int and value > 0


def _nonnegative_int(value):
    return type(value) is int and value >= 0


def _identity(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and not any(ord(c) < 32 for c in value)


def _binding(account, workspace, grant):
    if not all(map(_identity, (account, workspace, grant))):
        raise CreditRefusal("invalid grant binding")
    return {"account": account, "workspace": workspace, "grant": grant}


def _read(path):
    try:
        with path.open("rb") as f:
            raw = f.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise CreditRefusal("oversized ledger")
        d = json.loads(raw)
    except (OSError, ValueError, TypeError) as e:
        raise CreditRefusal("missing or unreadable ledger") from e
    if not isinstance(d, dict) or d.get("schema") != 1:
        raise CreditRefusal("invalid ledger schema")
    b = d.get("binding")
    if not isinstance(b, dict) or set(b) != {"account", "workspace", "grant"}:
        raise CreditRefusal("invalid stored binding")
    _binding(b["account"], b["workspace"], b["grant"])
    if not _positive_int(d.get("cap")) or d["cap"] > MAX_USD_MICROS:
        raise CreditRefusal("invalid cap")
    if not _positive_int(d.get("expires_at")):
        raise CreditRefusal("invalid expiry")
    if type(d.get("blocked")) is not bool:
        raise CreditRefusal("invalid blocked state")
    if not isinstance(d.get("entries"), dict):
        raise CreditRefusal("invalid entries")
    for key, row in d["entries"].items():
        if not _identity(key) or not isinstance(row, dict):
            raise CreditRefusal("invalid entry")
        if row.get("state") not in STATES or not _positive_int(row.get("reserved")):
            raise CreditRefusal("invalid reservation")
        if row["state"] == "settled":
            if not _nonnegative_int(row.get("actual")) or not _identity(row.get("proof")):
                raise CreditRefusal("invalid settlement")
        elif row["state"] == "proven_unsent" and not _identity(row.get("proof")):
            raise CreditRefusal("invalid unsent proof")
    return d


def _write(path, d):
    encoded = json.dumps(d, sort_keys=True, separators=(",", ":")).encode()
    if len(encoded) > MAX_BYTES:
        raise CreditRefusal("ledger capacity exceeded")
    fd, tmp = tempfile.mkstemp(prefix=".credit-cycle-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        dirfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextmanager
def _locked(path):
    path = Path(path)
    if not path.parent.is_dir():
        raise CreditRefusal("owned state directory missing")
    fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise CreditRefusal("invalid lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield path
    finally:
        os.close(fd)


def _exposure(d):
    return sum(
        row["actual"]
        if row["state"] == "settled"
        else 0
        if row["state"] == "proven_unsent"
        else row["reserved"]
        for row in d["entries"].values()
    )


def initialize(
    path, *, account, workspace, grant, cap, expires_at, verified_remaining, receipt, now=None
):
    """Explicit one-time operator initialization after live billing readback.

    Integration must validate the receipt against the bound credential,
    exclusive gateway ownership and the actual promotional-only balance.
    This primitive does not authenticate provider receipts.
    """
    now = int(time.time()) if now is None else now
    binding = _binding(account, workspace, grant)
    if not _identity(receipt) or not _positive_int(cap) or cap > MAX_USD_MICROS:
        raise CreditRefusal("invalid authorization")
    if not _positive_int(verified_remaining) or cap > verified_remaining:
        raise CreditRefusal("credit not funded")
    if not _positive_int(expires_at) or expires_at <= now:
        raise CreditRefusal("expired grant")
    with _locked(path) as p:
        if p.exists() or p.is_symlink():
            raise CreditRefusal("existing grant ledger must be reconciled")
        _write(
            p,
            {
                "schema": 1,
                "binding": binding,
                "cap": cap,
                "expires_at": expires_at,
                "receipt": receipt,
                "entries": {},
                "blocked": False,
            },
        )


def reserve(
    path,
    *,
    account,
    workspace,
    grant,
    attempt,
    upper_bound,
    now=None,
    expected_receipt=None,
    expected_expiry=None,
    expected_cap=None,
):
    """One durable action grant per exact attempt; duplicates never authorize send."""
    now = int(time.time()) if now is None else now
    if not _identity(attempt) or not _positive_int(upper_bound):
        raise CreditRefusal("invalid reservation")
    binding = _binding(account, workspace, grant)
    with _locked(path) as p:
        d = _read(p)
        if d["binding"] != binding:
            raise CreditRefusal("wrong credit grant")
        if expected_receipt is not None and d.get("receipt") != expected_receipt:
            raise CreditRefusal("wrong wallet receipt")
        if expected_expiry is not None and d["expires_at"] != expected_expiry:
            raise CreditRefusal("wrong grant expiry")
        if expected_cap is not None and d["cap"] != expected_cap:
            raise CreditRefusal("wrong grant ceiling")
        if attempt in d["entries"]:
            raise CreditRefusal("existing attempt; reconcile, do not resend")
        if d["blocked"] or now >= d["expires_at"]:
            raise CreditRefusal("grant blocked or expired")
        if upper_bound > d["cap"] - _exposure(d):
            raise CreditRefusal("credit ceiling")
        d["entries"][attempt] = {"state": "reserved", "reserved": upper_bound}
        _write(p, d)


def transition(path, *, attempt, state, proof=None, actual=None):
    """Unknown exposure is retained. Only a verified terminal proof releases it.

    Integration must authenticate a proof, verify full usage across all charges,
    and establish that a proven-unsent action never reached the provider.
    """
    if state not in {"unknown", "settled", "proven_unsent"}:
        raise CreditRefusal("invalid transition")
    with _locked(path) as p:
        d = _read(p)
        row = d["entries"].get(attempt)
        if row is None:
            raise CreditRefusal("unknown attempt")
        if row["state"] in {"settled", "proven_unsent"}:
            if (
                row["state"] == state
                and row.get("proof") == proof
                and (state != "settled" or row.get("actual") == actual)
            ):
                return  # same verified terminal receipt is idempotent
            raise CreditRefusal("terminal receipt conflict")
        if state == "unknown":
            row["state"] = state
        elif not _identity(proof):
            raise CreditRefusal("missing verified proof")
        elif state == "proven_unsent":
            row.update(state=state, proof=proof)
        else:
            if not _nonnegative_int(actual):
                raise CreditRefusal("unknown actual charge")
            row.update(state=state, proof=proof, actual=actual)
            if actual > row["reserved"]:
                d["blocked"] = True
        if _exposure(d) > d["cap"]:
            d["blocked"] = True
        _write(p, d)


def snapshot(path):
    with _locked(path) as p:
        d = _read(p)
        return {
            "binding": d["binding"],
            "cap": d["cap"],
            "exposure": _exposure(d),
            "remaining": max(0, d["cap"] - _exposure(d)),
            "blocked": d["blocked"],
            "expires_at": d["expires_at"],
            "entries": len(d["entries"]),
        }


def verify_binding(
    path, *, account, workspace, grant, expected_receipt, expected_expiry, expected_cap, now
):
    """Read-only initial custody validation; never initialize or reset grant debt."""
    with _locked(path) as p:
        d = _read(p)
        if (
            d["binding"] != _binding(account, workspace, grant)
            or d.get("receipt") != expected_receipt
            or d["expires_at"] != expected_expiry
            or d["cap"] != expected_cap
            or d["blocked"]
            or now >= d["expires_at"]
        ):
            raise CreditRefusal("ledger authority mismatch")
