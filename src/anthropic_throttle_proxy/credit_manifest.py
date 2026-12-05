"""Deployment-pinned promotional authority for the normal gateway executable.

The systemd credential is an independently approved manifest, not a billing
collector or proof of account identity by itself. The deployment pin must be
set from an accepted real wallet/key/rate attestation. Never generate that pin
from arbitrary observed JSON or initialize a ledger during application startup.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
import time
from dataclasses import fields
from pathlib import Path

from . import credit_cycle
from .credit_admission import GrantAdmission, VerifiedGrantScope
from .credit_quote import AttestedRate, digest, positive

_FILENAME = "promotional-grant.json"
_MAX_BYTES = 256 * 1024


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate manifest field")
        value[key] = item
    return value


def _object(value, names):
    if not isinstance(value, dict) or set(value) != set(names):
        raise ValueError("incorrect promotional manifest shape")
    return value


def _read_credential(directory):
    path = Path(directory)
    if not path.is_absolute():
        raise ValueError("systemd credential directory must be absolute")
    dfd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fd = os.open(_FILENAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid not in (0, os.geteuid())
                or info.st_mode & 0o077
                or not 0 < info.st_size <= _MAX_BYTES
            ):
                raise ValueError("promotional credential must be private regular data")
            with os.fdopen(fd, "rb", closefd=False) as handle:
                data = handle.read(_MAX_BYTES + 1)
            if len(data) != info.st_size:
                raise ValueError("promotional credential changed during read")
            return data
        finally:
            os.close(fd)
    finally:
        os.close(dfd)


def consume_fable_activation(pin, *, directory=None):
    """Claim a single externally armed activation in the independent runtime directory.

    Both files vanish on reboot. Restoring the home ledger or restarting the
    gateway cannot mint another activation. One link wins across processes.
    """
    if not digest(pin):
        return False
    directory = directory or Path(f"/run/user/{os.getuid()}/throttler-fable")
    try:
        dfd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        parent = os.fstat(dfd)
        if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise ValueError("invalid Fable activation directory")
        source, used = "armed-" + pin, "used-" + pin
        try:
            info = os.stat(source, dir_fd=dfd, follow_symlinks=False)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or info.st_size != 0
            ):
                raise ValueError("invalid Fable activation marker")
            os.link(source, used, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
        except (FileNotFoundError, FileExistsError):
            return False
        os.unlink(source, dir_fd=dfd)
        return True
    finally:
        os.close(dfd)


def load_systemd_guard(*, environ=None, clock=None, provider_billing=False):
    """Use only the fixed systemd credential and independently pinned digest.

    No credential secret is read here; the existing physical egress fence
    compares the actual outgoing key digest against this verified binding.
    The grant ledger must already exist and match the attested opening cap.
    """
    env = os.environ if environ is None else environ
    clock = clock or (lambda: int(time.time()))
    try:
        pin = env.get("THROTTLE_PROMOTIONAL_GRANT_SHA256")
        directory = env.get("CREDENTIALS_DIRECTORY")
        if not digest(pin) or not directory:
            raise ValueError("missing approved grant pin or credential")
        raw = _read_credential(directory)
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), pin):
            raise ValueError("promotional credential digest mismatch")
        manifest = _object(
            json.loads(raw, object_pairs_hook=_unique),
            {
                "schema",
                "wallet_observed_at",
                "authority_valid_until",
                "cap_micros",
                "ledger_path",
                "scope",
                "rates",
            },
        )
        now = clock()
        observed = manifest["wallet_observed_at"]
        valid_until = manifest["authority_valid_until"]
        cap = manifest["cap_micros"]
        if (
            type(manifest["schema"]) is not int
            or manifest["schema"] != 1
            or type(now) is not int
            or not positive(observed)
            or not positive(valid_until)
            or not observed <= now < valid_until
            or not positive(cap)
            or cap > credit_cycle.MAX_USD_MICROS
        ):
            raise ValueError("invalid or stale promotional authority")
        scope_fields = {f.name for f in fields(VerifiedGrantScope)} - {
            "authority_valid_until",
            "authorized_cap_micros",
        }
        scope = VerifiedGrantScope(
            **_object(manifest["scope"], scope_fields),
            authority_valid_until=valid_until,
            authorized_cap_micros=cap,
        )
        if not scope.credential_sha256 or not scope.api_version:
            raise ValueError("missing exact credential binding")
        if not isinstance(manifest["rates"], list) or not manifest["rates"]:
            raise ValueError("no attested rates")
        rate_fields = {f.name for f in fields(AttestedRate)}
        rates = tuple(
            AttestedRate(**_object({"pi_adaptive_cache": False, **row}, rate_fields))
            for row in manifest["rates"]
        )
        if not provider_billing and any(
            not rate.valid_from <= now < rate.valid_until for rate in rates
        ):
            raise ValueError("stale tariff")
        if not isinstance(manifest["ledger_path"], str):
            raise ValueError("invalid ledger path")
        path = Path(manifest["ledger_path"])
        if not path.is_absolute() or path.resolve() != path:
            raise ValueError("ledger must have canonical absolute path")
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise ValueError("ledger must be private regular data")
        credit_cycle.verify_binding(
            path,
            account=scope.account,
            workspace=scope.workspace,
            grant=scope.grant,
            expected_receipt=scope.wallet_receipt_sha256,
            expected_expiry=scope.expires_at,
            expected_cap=cap,
            now=now,
        )
        return GrantAdmission(path, scope, rates, clock=clock)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, credit_cycle.CreditRefusal):
        # Never include paths, receipt contents, credential digests or tokens.
        raise ValueError("promotional route requires an approved current app grant") from None
