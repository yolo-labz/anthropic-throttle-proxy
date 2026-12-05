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
import secrets
import stat
import time
from contextlib import contextmanager
from pathlib import Path

MAX_BYTES = 4 * 1024 * 1024
MAX_USD_MICROS = 200_000_000
STATES = {"reserved", "unknown", "bounded", "settled", "proven_unsent"}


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


def _private_regular(info):
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
        or info.st_mode & 0o077
    ):
        raise CreditRefusal("ledger custody mismatch")


def _read(path):
    try:
        path.check()
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=path.dirfd)
        with os.fdopen(fd, "rb") as f:
            _private_regular(os.fstat(f.fileno()))
            path.read_identity = _identity_of(os.fstat(f.fileno()))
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
        if row["state"] == "bounded" and (
            not _nonnegative_int(row.get("upper"))
            or row["upper"] > row["reserved"]
            or not _identity(row.get("proof"))
        ):
            raise CreditRefusal("invalid confirmed billing bound")
        if row["state"] == "settled":
            if not _nonnegative_int(row.get("actual")) or not _identity(row.get("proof")):
                raise CreditRefusal("invalid settlement")
        elif row["state"] == "proven_unsent" and not _identity(row.get("proof")):
            raise CreditRefusal("invalid unsent proof")
    return d


def _identity_of(info):
    return info.st_dev, info.st_ino


def _open_parent(parent):
    # Walk every component without following links, including intermediate ones.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for component in parent.parts[1:]:
            if component in ("", ".", ".."):
                raise CreditRefusal("ambiguous state directory")
            next_fd = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise CreditRefusal("owned state directory custody mismatch")
        return fd
    except BaseException:
        os.close(fd)
        raise


class _Anchored:
    def __init__(self, parent, name, dirfd, lockfd):
        self.parent = parent
        self.name = name
        self.dirfd = dirfd
        self.lockfd = lockfd
        self.lock_name = name + ".lock"
        self.read_identity = None

    def check(self):
        try:
            current = _open_parent(self.parent)
            try:
                if _identity_of(os.fstat(current)) != _identity_of(os.fstat(self.dirfd)):
                    raise CreditRefusal("state directory identity changed")
            finally:
                os.close(current)
            held = os.fstat(self.lockfd)
            live = os.stat(self.lock_name, dir_fd=self.dirfd, follow_symlinks=False)
            _private_regular(held)
            _private_regular(live)
            if _identity_of(live) != _identity_of(held):
                raise CreditRefusal("ledger lock identity changed")
        except OSError as e:
            raise CreditRefusal("unavailable ledger custody") from e

    def entry(self):
        try:
            return os.stat(self.name, dir_fd=self.dirfd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def exists(self):
        self.check()
        return self.entry() is not None

    def check_entry(self):
        self.check()
        info = self.entry()
        if info is not None:
            _private_regular(info)
        if (None if info is None else _identity_of(info)) != self.read_identity:
            raise CreditRefusal("ledger identity changed")


def _write(path, d):
    encoded = json.dumps(d, sort_keys=True, separators=(",", ":")).encode()
    if len(encoded) > MAX_BYTES:
        raise CreditRefusal("ledger capacity exceeded")
    path.check_entry()
    tmp = ".credit-cycle-" + secrets.token_hex(16)
    try:
        fd = os.open(
            tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=path.dirfd
        )
    except OSError as e:
        raise CreditRefusal("cannot create ledger staging file") from e
    replaced = False
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())
            staged = _identity_of(os.fstat(f.fileno()))
            _private_regular(os.fstat(f.fileno()))
        path.check_entry()
        live = os.stat(tmp, dir_fd=path.dirfd, follow_symlinks=False)
        _private_regular(live)
        if _identity_of(live) != staged:
            raise CreditRefusal("ledger staging identity changed")
        os.replace(tmp, path.name, src_dir_fd=path.dirfd, dst_dir_fd=path.dirfd)
        replaced = True
        os.fsync(path.dirfd)
        path.check()
        live = path.entry()
        if live is None or _identity_of(live) != staged:
            raise CreditRefusal("ledger commit identity changed; reconcile")
        _private_regular(live)
    except OSError as e:
        raise CreditRefusal("ledger write uncertain; reconcile") from e
    finally:
        if not replaced:
            try:
                os.unlink(tmp, dir_fd=path.dirfd)
            except OSError as e:
                raise CreditRefusal("ledger staging cleanup uncertain; reconcile") from e


@contextmanager
def _locked(path):
    path = Path(path).absolute()
    if path.name in ("", ".", ".."):
        raise CreditRefusal("invalid ledger name")
    try:
        dirfd = _open_parent(path.parent)
    except OSError as e:
        raise CreditRefusal("unavailable ledger custody") from e
    try:
        try:
            fd = os.open(
                path.name + ".lock",
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
                dir_fd=dirfd,
            )
        except OSError as e:
            raise CreditRefusal("unavailable ledger lock") from e
        try:
            _private_regular(os.fstat(fd))
            fcntl.flock(fd, fcntl.LOCK_EX)
            anchor = _Anchored(path.parent, path.name, dirfd, fd)
            anchor.check()
            yield anchor
        finally:
            os.close(fd)
    finally:
        os.close(dirfd)


def _exposure(d):
    return sum(
        row["actual"]
        if row["state"] == "settled"
        else row["upper"]
        if row["state"] == "bounded"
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
        if p.exists():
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


def bind_provider_response(path, attempt, response):
    """Attach a response to this physical attempt. Its monetary exposure stays unchanged."""
    with _locked(path) as p:
        d = _read(p)
        row = d["entries"].get(attempt)
        if not row or row["state"] != "reserved" or "response" in row:
            raise CreditRefusal("physical response already bound or unavailable")
        row["response"] = response
        _write(p, d)


def confirm_billed_bound(path, *, attempt, request_id, upper, proof):
    """Tighten a successful request's upper bound after independent verification."""
    if not _nonnegative_int(upper) or not _identity(proof) or not _identity(request_id):
        raise CreditRefusal("invalid confirmed usage")
    with _locked(path) as p:
        d = _read(p)
        row = d["entries"].get(attempt)
        if not row or (row.get("response") or {}).get("request_id") != request_id:
            raise CreditRefusal("unbound provider billing evidence")
        if row["state"] == "bounded" and row["upper"] == upper and row["proof"] == proof:
            return
        if row["state"] != "reserved" or upper > row["reserved"]:
            raise CreditRefusal("conflicting confirmed usage")
        row.update(state="bounded", upper=upper, proof=proof)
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
        if row["state"] == "bounded" and state != "settled":
            raise CreditRefusal("confirmed usage already exists")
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
            if actual > row.get("upper", row["reserved"]):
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
