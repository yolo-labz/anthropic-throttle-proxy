"""Expire only marked, verified local caches while the publisher holds its lock."""

import asyncio
import json
import os
import re
import shutil
import stat
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

from snapshots import atomic_json

GENERATION = re.compile(r"lake-[0-9a-f]{8}")
BRT = timezone(timedelta(hours=-3))


def _owned(path, kind):
    attrs = path.lstat()
    if not kind(attrs.st_mode) or attrs.st_uid != os.getuid() or attrs.st_mode & 0o022:
        raise ValueError(f"not an owner-controlled cache path: {path}")
    return attrs


def _document(path):
    _owned(path, stat.S_ISREG)
    return json.loads(path.read_bytes())


def _day(epoch):
    return datetime.fromtimestamp(epoch, BRT).date()


def _kept(epochs, now):
    ordered = sorted(epochs, key=lambda g: (epochs[g], g), reverse=True)
    keep = set(ordered[:12])
    today = _day(now)
    daily = set()
    for generation in ordered:
        day = _day(epochs[generation])
        if today - timedelta(days=6) <= day <= today and day not in daily:
            daily.add(day)
            keep.add(generation)
    return keep


def _members(caches, marker):
    source, *dirs = caches
    source_attrs = _owned(source, stat.S_ISREG)
    if [source_attrs.st_dev, source_attrs.st_ino, source_attrs.st_size] != marker["source"]:
        raise ValueError("warehouse copy identity changed")
    members = [source]
    mart_payload = None
    for directory in dirs:
        attrs = _owned(directory, stat.S_ISDIR)
        if directory.is_mount() or attrs.st_dev != directory.parent.stat().st_dev:
            raise ValueError("generation directory is a mount")
        manifest = directory / "manifest.json"
        _owned(manifest, stat.S_ISREG)
        raw = manifest.read_bytes()
        payload = json.loads(raw)
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if mart_payload is None:
            if sha256(raw).hexdigest() != marker["manifest_sha256"]:
                raise ValueError("generation manifest changed")
            mart_payload = canonical
        elif canonical != mart_payload:
            # objectstore.download reformats JSON; compare its content with the pinned mart.
            raise ValueError("mirror manifest changed")
        files = ["manifest.json", "producer-receipt.json"]
        pointer = directory / "latest.json"
        if directory == dirs[0] and os.path.lexists(pointer):
            # objectstore.publish creates this local pointer only on a new upload.
            if _document(pointer) != {
                "run_id": directory.name,
                "manifest_sha256": sha256(canonical.encode()).hexdigest(),
            }:
                raise ValueError("mart upload pointer changed")
            files.append(pointer.name)
        for table in payload["tables"]:
            if not re.fullmatch(r"[a-z][a-z0-9_]*", table):
                raise ValueError("unexpected mart name")
            files.append(table + ".parquet")
        if {p.name for p in directory.iterdir()} != set(files):
            raise ValueError("unexpected generation members")
        members.append(directory)
        for name in files:
            path = directory / name
            _owned(path, stat.S_ISREG)
            members.append(path)
    if Path(str(source) + ".wal").exists() or source_attrs.st_nlink != 1:
        raise ValueError("warehouse copy has a WAL or extra hard links")
    return members


def _open_members(paths):
    # lsof may exit 1 when only some of the requested files are open. Treat output
    # as busy with either exit code. A failed or unavailable check blocks deletion.
    lsof = shutil.which("lsof")
    if lsof is None or not Path(lsof).is_absolute():
        raise ValueError("open-file checker is unavailable")

    async def check():
        process = await asyncio.create_subprocess_exec(
            lsof,
            "-w",
            "-Fpn",
            "--",
            *map(str, paths),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(20):
                out, err = await process.communicate()
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.communicate()
        if process.returncode not in (0, 1) or err:
            raise ValueError("open-file check failed")
        return bool(out)

    return asyncio.run(check())


def _hidden(path):
    return path.with_name(".retiring-" + path.name)


def _identity(path):
    attrs = path.lstat()
    identity = [attrs.st_dev, attrs.st_ino]
    # A partial removal changes directory size and mtime, but not its inode.
    if stat.S_ISREG(attrs.st_mode):
        identity.extend([attrs.st_size, attrs.st_mtime_ns])
    return identity


def _remaining(caches, intent):
    """Only resume previously checked members, even if both manifests are gone."""
    if not isinstance(intent, dict) or not all(str(path) in intent for path in caches):
        raise ValueError("invalid retirement record")
    members = []
    for original in caches:
        path = _hidden(original)
        if os.path.lexists(original):
            if os.path.lexists(path):
                raise ValueError("both live and retired cache exist")
            path = original
        elif not os.path.lexists(path):
            continue
        if original == caches[0]:
            attrs = _owned(path, stat.S_ISREG)
            if attrs.st_nlink != 1 or any(
                os.path.lexists(str(p) + ".wal") for p in (original, path)
            ):
                raise ValueError("warehouse copy has a WAL or extra hard links")
        else:
            _owned(path, stat.S_ISDIR)
            if path.is_mount():
                raise ValueError("retiring directory is a mount")
            for child in path.iterdir():
                _owned(child, stat.S_ISREG)
                if intent.get(str(original / child.name)) != _identity(child):
                    raise ValueError("retiring generation member changed")
                members.append(child)
        if intent.get(str(original)) != _identity(path):
            raise ValueError("retiring cache changed")
        members.append(path)
    return members


def _retire(caches):
    # Filesystems cannot rename all three together. Detach both manifests first;
    # on a rename failure restore the names before deleting a single byte.
    moved = []
    try:
        for path in (*caches[1:], caches[0]):
            if not os.path.lexists(path):
                continue
            retired = _hidden(path)
            if os.path.lexists(retired):
                raise ValueError(f"pending retirement requires inspection: {retired}")
            path.rename(retired)
            moved.append((path, retired))
    except (OSError, ValueError):
        for path, retired in reversed(moved):
            retired.rename(path)
        raise
    for path in (*caches[1:], caches[0]):
        retired = _hidden(path)
        if not os.path.lexists(retired):
            continue
        if retired.is_dir():
            shutil.rmtree(retired)
        else:
            retired.unlink()


def prune(state, result, now):
    """Opt in with publish-retention-pins.json; pre-existing caches stay unmarked."""
    config = state / "publish-retention-pins.json"
    if not os.path.lexists(config):
        return {"state": "disabled"}
    _owned(state, stat.S_ISDIR)
    pins = _document(config)
    if not isinstance(pins, list) or not all(
        isinstance(g, str) and GENERATION.fullmatch(g) for g in pins
    ):
        raise ValueError("retention pins must be a list of generation names")
    current = _document(state / "publish-state.json")
    generation = current["generation"]
    if not GENERATION.fullmatch(generation) or generation != result["generation"]:
        raise ValueError("accepted pointer changed")
    warehouse = (state / "warehouse-modeler").resolve(strict=True)
    marts, mirror = state / "marts", state / "mirror"
    for path in (warehouse, marts, mirror):
        _owned(path, stat.S_ISDIR)
    roots = (warehouse, marts.resolve(), mirror.resolve())
    if len(set(roots)) != 3 or any(a in b.parents for a in roots for b in roots):
        raise ValueError("cache roots overlap")
    registry = state / "publish-retention-managed.json"
    managed = _document(registry) if os.path.lexists(registry) else {}
    if not isinstance(managed, dict) or not all(GENERATION.fullmatch(g) for g in managed):
        raise ValueError("invalid managed generation manifest")
    if result["state"] == "published" and generation not in managed:
        source = _owned(warehouse / f"lake-{generation}.duckdb", stat.S_ISREG)
        managed[generation] = {
            "epoch": current["published_epoch"],
            "source": [source.st_dev, source.st_ino, source.st_size],
            "manifest_sha256": result["manifest_sha256"],
        }
        atomic_json(registry, managed)
    epochs = {g: m["epoch"] for g, m in managed.items()}
    keep = _kept(epochs, now) | set(pins) | {generation}
    removed = []
    skipped = {}
    # ponytail: examine at most eight old bundles per hourly run. A large legacy
    # backlog needs its own reviewed retirement list, not a live bulk migration.
    for old in sorted(epochs.keys() - keep, key=epochs.get, reverse=True)[:8]:
        caches = (warehouse / f"lake-{old}.duckdb", marts / old, mirror / old)
        try:
            marker = managed[old]
            if "retiring" in marker:
                members = _remaining(caches, marker["retiring"])
            else:
                if any(os.path.lexists(_hidden(path)) for path in caches):
                    raise ValueError("untracked retirement requires inspection")
                members = _members(caches, marker)
            if members and _open_members(members):
                skipped[old] = "cache is open"
                continue
            if "retiring" not in marker:
                # Persist proof before the first rename. Never infer ownership from a prefix.
                marker["retiring"] = {str(path): _identity(path) for path in members}
                atomic_json(registry, managed)
            _retire(caches)
        except (KeyError, OSError, ValueError) as exc:
            skipped[old] = str(exc)
            continue
        del managed[old]
        removed.append(old)
    if removed:
        atomic_json(registry, managed)
    return {"state": "enabled", "removed": removed, "skipped": skipped}
