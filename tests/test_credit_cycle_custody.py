"""Regression coverage for descriptor-anchored grant ledger custody."""

import json
import os

import pytest

from anthropic_throttle_proxy import credit_cycle as c

BINDING = dict(account="fixture-account", workspace="fixture-workspace", grant="fixture-grant")


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "private" / "ledger"
    path.parent.mkdir(mode=0o700)
    c.initialize(
        path,
        **BINDING,
        cap=100,
        verified_remaining=100,
        receipt="fixture-receipt",
        expires_at=100,
        now=1,
    )
    return path


def reserve(path):
    c.reserve(
        path,
        **BINDING,
        attempt="attempt",
        upper_bound=50,
        now=2,
        expected_receipt="fixture-receipt",
        expected_expiry=100,
        expected_cap=100,
    )


def test_private_ledger(ledger):
    reserve(ledger)
    assert c.snapshot(ledger)["exposure"] == 50


@pytest.mark.parametrize(
    "case",
    [
        "ledger_symlink",
        "ledger_hardlink",
        "ledger_public",
        "lock_public",
        "lock_hardlink",
        "directory_public",
        "directory_alias",
    ],
)
def test_unsafe_custody_refuses_without_mutation(ledger, case):
    path = ledger
    lock = path.with_name(path.name + ".lock")
    if case == "ledger_symlink":
        target = path.with_name("target")
        path.rename(target)
        path.symlink_to(target)
    elif case == "ledger_hardlink":
        os.link(path, path.with_name("alias"))
    elif case == "ledger_public":
        path.chmod(0o644)
    elif case == "lock_public":
        lock.chmod(0o666)
    elif case == "lock_hardlink":
        os.link(lock, path.with_name("alias"))
    elif case == "directory_public":
        path.parent.chmod(0o755)
    elif case == "directory_alias":
        alias = path.parent.parent / "alias"
        alias.symlink_to(path.parent, target_is_directory=True)
        path = alias / path.name
    before = path.read_bytes()
    with pytest.raises(c.CreditRefusal):
        reserve(path)
    assert path.read_bytes() == before


@pytest.mark.parametrize("case", ["directory", "lock", "ledger"])
def test_precommit_replacement_refused(ledger, monkeypatch, case):
    before = ledger.read_bytes()
    original = c._write

    def replace_before_write(anchor, document):
        if case == "directory":
            ledger.parent.rename(ledger.parent.with_name("moved"))
            ledger.parent.mkdir(mode=0o700)
            ledger.write_bytes(before)
        elif case == "lock":
            lock = ledger.with_name(ledger.name + ".lock")
            lock.rename(lock.with_name("old-lock"))
            lock.touch(mode=0o600)
        else:
            ledger.rename(ledger.with_name("old-ledger"))
            ledger.write_bytes(before)
        original(anchor, document)

    monkeypatch.setattr(c, "_write", replace_before_write)
    with pytest.raises(c.CreditRefusal):
        reserve(ledger)
    assert ledger.read_bytes() == before


def test_rename_during_commit_denies_permit_and_preserves_reservation(ledger, monkeypatch):
    before = ledger.read_bytes()
    moved = ledger.parent.with_name("moved")
    original = os.replace

    def replace(src, dst, **kwargs):
        ledger.parent.rename(moved)
        ledger.parent.mkdir(mode=0o700)
        ledger.write_bytes(before)
        return original(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(c.CreditRefusal):
        reserve(ledger)
    assert ledger.read_bytes() == before
    assert json.loads((moved / ledger.name).read_bytes())["entries"]["attempt"]["reserved"] == 50


def test_missing_staging_file_fails_closed(ledger, monkeypatch):
    before = ledger.read_bytes()

    def remove_staging_then_fail(src, dst, **kwargs):
        os.unlink(src, dir_fd=kwargs["src_dir_fd"])
        raise FileNotFoundError("staging removed")

    monkeypatch.setattr(os, "replace", remove_staging_then_fail)
    with pytest.raises(c.CreditRefusal, match="staging cleanup uncertain"):
        reserve(ledger)
    assert ledger.read_bytes() == before


def test_successful_replace_does_not_unlink_staging_name(ledger, monkeypatch):
    unlink = os.unlink

    def refuse_staging_unlink(path, *args, **kwargs):
        if str(path).startswith(".credit-cycle-"):
            pytest.fail("committed staging name must not be unlinked")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", refuse_staging_unlink)
    reserve(ledger)
    assert c.snapshot(ledger)["exposure"] == 50
