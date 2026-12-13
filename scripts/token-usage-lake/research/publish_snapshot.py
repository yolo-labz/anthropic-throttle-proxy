#!/usr/bin/env python3
"""Publish one immutable generation of the warehouse marts from a receipted lake snapshot.

Replacement for the lost `publisher-1ed1e65509d6` closure and for `publish_live.sh`, whose
defects are fixed here rather than carried over:

* the snapshot is proven EXACTLY: the lake's own completion receipt is read before and after
  the copy and must name the same run, the copy's SHA-256 must equal the host's, and every
  fact table must hold exactly the receipt's row count (the old check accepted 90 %);
* a generation is never deleted or rebuilt in place: marts and the Parquet mirror are built in
  a staging directory, member-verified against the marts manifest, and renamed into place
  atomically; an existing generation must verify identical or the run is refused;
* nothing here touches Rill, Docker or Dagster: the accepted Rill keeps serving its generation
  until its owner switches it; this script only writes `$STATE/marts`, `$STATE/mirror`, the
  receipt and the state file;
* one durable receipt per run (counts, hashes and ages only; no payload, no credential) keeps
  source-event freshness (`observed_through`) apart from collection freshness (`completed`).

Usage: publish_snapshot.py [--dry-run] [--receipt-file F --lake-file F]
(the two files replace the ssh transport).
Exit: 0 published / unchanged / dry run; 1 refused (nothing published); 75 lock held elsewhere.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import marts
import objectstore
from snapshots import atomic_json

FACT_TABLES = ("calls", "requests", "tasks", "tool_invocations")
EX_TEMPFAIL = 75
SCHEMA = "token-marts-publish-receipt/v1"


class Refused(RuntimeError):
    """The snapshot or the generation cannot be proven; nothing was published."""


def say(message):
    print(f"{time.strftime('%d/%m/%Y %H:%M:%S')} {message}", flush=True)


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def run_id_of(receipt):
    value = receipt.get("run_id") if isinstance(receipt, dict) else None
    if not isinstance(value, str) or len(value) < 8:
        raise Refused("lake receipt has no run_id")
    return value


def check_receipt(receipt):
    """A receipt is usable only if the lake itself called the run accepted and quality-passed."""
    run_id_of(receipt)
    if receipt.get("accepted") is not True:
        raise Refused("lake receipt is not accepted")
    quality = (receipt.get("data_quality") or {}).get("quality_status")
    if quality not in ("passed", "ok"):
        raise Refused(f"lake data quality is {quality!r}")
    counts = receipt.get("fact_counts")
    if not isinstance(counts, dict) or not all(
        isinstance(counts.get(table), int) and counts[table] > 0 for table in FACT_TABLES
    ):
        raise Refused("lake receipt has no positive fact count for every fact table")
    for key in ("observed_through_epoch", "completed_epoch"):
        if not isinstance(receipt.get(key), (int, float)):
            raise Refused(f"lake receipt has no numeric {key}")


class SshTransport:
    """The existing production path: read the receipt and copy the lake on the Dokku host."""

    def __init__(self, host, lake, receipt):
        self.host, self.lake, self.receipt = host, lake, receipt

    def _ssh(self, command):
        return subprocess.run(
            ["ssh", "-o", "BatchMode=yes", self.host, command],
            check=True,
            capture_output=True,
            text=True,
            timeout=600,
        ).stdout

    def read_receipt(self):
        return self._ssh(f"sudo -n cat '{self.receipt}'")

    def copy_lake(self, destination):
        remote = self._ssh(
            f"sudo -n cp '{self.lake}' /tmp/lake-copy.duckdb && "
            "sudo -n chown $(id -u):$(id -g) /tmp/lake-copy.duckdb && "
            "sha256sum /tmp/lake-copy.duckdb"
        ).split()[0]
        subprocess.run(
            ["rsync", "-a", f"{self.host}:/tmp/lake-copy.duckdb", str(destination)],
            check=True,
            timeout=1800,
        )
        self._ssh("rm -f /tmp/lake-copy.duckdb")
        return remote


class FileTransport:
    """Local files in place of ssh: tests and dry rehearsals."""

    def __init__(self, receipt_file, lake_file):
        self.receipt_file, self.lake_file = Path(receipt_file), Path(lake_file)

    def read_receipt(self):
        return self.receipt_file.read_text()

    def copy_lake(self, destination):
        shutil.copyfile(self.lake_file, destination)
        return sha256_file(self.lake_file)


def count_rows(path):
    import duckdb

    connection = duckdb.connect(str(path), read_only=True)
    try:
        return {
            table: connection.execute(f"select count(*) from {table}").fetchone()[0]
            for table in FACT_TABLES
        }
    finally:
        connection.close()


def prove_snapshot(transport, copy_path):
    """Return (receipt, receipt_text, copy_sha256, counts), or raise Refused."""
    before_text = transport.read_receipt()
    before = json.loads(before_text)
    check_receipt(before)
    remote_sha = transport.copy_lake(copy_path)
    local_sha = sha256_file(copy_path)
    if remote_sha != local_sha:
        raise Refused(f"transfer hash mismatch ({remote_sha[:12]} != {local_sha[:12]})")
    after = json.loads(transport.read_receipt())
    if run_id_of(after) != run_id_of(before):
        raise Refused("the lake completed another run during the copy; retry on the next tick")
    counts = count_rows(copy_path)
    expected = before["fact_counts"]
    wrong = {t: (counts[t], expected[t]) for t in FACT_TABLES if counts[t] != expected[t]}
    if wrong:
        raise Refused(f"copy is not the receipted snapshot (copy, receipt): {wrong}")
    return before, before_text, local_sha, counts


def members_of(directory):
    """name -> {sha256, bytes} for every file of a generation directory, from the bytes on disk."""
    root = Path(directory)
    return {
        str(path.relative_to(root)): {"sha256": sha256_file(path), "bytes": path.stat().st_size}
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.name != objectstore.POINTER
    }


def check_members(directory, manifest):
    """Every table the marts manifest names is present with its hash, and nothing else is."""
    members = members_of(directory)
    expected = {f"{name}.parquet": entry["sha256"] for name, entry in manifest["tables"].items()}
    expected["manifest.json"] = None
    actual = {name: entry["sha256"] for name, entry in members.items()}
    for name, sha in expected.items():
        if name not in actual:
            raise Refused(f"member {name} is missing")
        if sha is not None and actual[name] != sha:
            raise Refused(f"member {name} does not match the manifest")
    extra = sorted(set(actual) - set(expected))
    if extra:
        raise Refused(f"unexpected members: {extra}")
    return members


def install(staging, final, manifest):
    """Rename a verified staging directory into place. An existing generation must be identical."""
    if final.exists():
        existing = json.loads((final / "manifest.json").read_text())
        if json.dumps(existing, sort_keys=True) != json.dumps(manifest, sort_keys=True):
            raise Refused(
                f"generation directory {final.name} exists with different content; not touched"
            )
        shutil.rmtree(staging)
        return False
    os.rename(staging, final)
    return True


def swap_symlink(link, target):
    temporary = link.with_name(f".{link.name}.{os.getpid()}")
    if temporary.is_symlink() or temporary.exists():
        temporary.unlink()
    os.symlink(target, temporary)
    os.replace(temporary, link)


def publish_generation(args, transport, state):
    marts_root, mirror_root = state / "marts", state / "mirror"
    copies = state / "warehouse-modeler"
    for directory in (marts_root, mirror_root, copies, state / "publish-receipts"):
        directory.mkdir(parents=True, exist_ok=True)
    state_file = state / "publish-state.json"
    try:
        previous = json.loads(state_file.read_text())
    except (OSError, ValueError):
        previous = {}

    receipt0 = json.loads(transport.read_receipt())
    check_receipt(receipt0)
    lake_run = run_id_of(receipt0)
    generation = f"lake-{lake_run[:8]}"
    say(
        f"lake run {lake_run} (generation {generation}), "
        f"last published {previous.get('lake_run', 'none')}"
    )
    if previous.get("lake_run") == lake_run and not args.dry_run:
        say("no change since the last publish; nothing to do")
        return 0

    copy_path = copies / f"lake-{generation}.duckdb"
    if copy_path.exists():
        copy_path.unlink()  # a stale partial copy is a scratch file, never a generation
    receipt, receipt_text, copy_sha, counts = prove_snapshot(transport, copy_path)
    if run_id_of(receipt) != lake_run:
        raise Refused("the lake completed another run before the copy; retry on the next tick")
    say(
        f"snapshot proven: sha256 {copy_sha[:12]}, "
        f"counts {json.dumps(counts, sort_keys=True)} == receipt"
    )
    if args.dry_run:
        say("dry run: stopping before build and publish")
        return 0

    provenance = {
        "kind": "live_lake_copy",
        "lake_run_id": receipt["run_id"],
        "lake_accepted": receipt["accepted"],
        "lake_quality_status": receipt["data_quality"]["quality_status"],
        "lake_data_quality": receipt["data_quality"],
        "lake_fact_counts": receipt["fact_counts"],
        "lake_observed_through_epoch": receipt["observed_through_epoch"],
        "lake_completed_epoch": receipt["completed_epoch"],
        "lake_copy_sha256": copy_sha,
    }
    final = marts_root / generation
    if final.exists():
        manifest = json.loads((final / "manifest.json").read_text())
        check_members(final, manifest)
        say(f"generation {generation} already built and verified; reusing it")
    else:
        staging = Path(tempfile.mkdtemp(prefix=f".stage-{generation}-", dir=marts_root))
        shutil.rmtree(staging)  # marts.build wants to create the directory itself
        try:
            manifest = marts.build(str(copy_path), str(staging), provenance=provenance)
            check_members(staging, manifest)
            install(staging, final, manifest)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
    members = check_members(final, manifest)

    store_receipt = objectstore.publish(final, args.base, run_id=generation, deep=True)
    say(f"published {generation} (reused={store_receipt.get('reused')})")

    mirror = mirror_root / generation
    if not mirror.exists():
        staging = Path(tempfile.mkdtemp(prefix=f".stage-{generation}-", dir=mirror_root))
        try:
            objectstore.download(staging, args.base, run_id=generation)
            downloaded = json.loads((staging / "manifest.json").read_text())
            if json.dumps(downloaded, sort_keys=True) != json.dumps(manifest, sort_keys=True):
                raise Refused("the published manifest differs from the built one")
            check_members(staging, downloaded)
            os.rename(staging, mirror)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
    mirror_members = check_members(mirror, manifest)
    swap_symlink(mirror_root / "current", generation)

    now = time.time()
    publication = {
        "schema": SCHEMA,
        "result": "published",
        "generation": generation,
        "published_epoch": now,
        "publisher": {
            "store_path": os.environ.get("PUBLISHER_STORE_PATH"),
            "script_sha256": sha256_file(Path(__file__)),
        },
        "lake": {
            "run_id": lake_run,
            "receipt_sha256": hashlib.sha256(receipt_text.encode()).hexdigest(),
            "copy_sha256": copy_sha,
            "fact_counts": counts,
            "observed_through_epoch": receipt["observed_through_epoch"],
            "completed_epoch": receipt["completed_epoch"],
        },
        "freshness": {
            "source_event_age_s": round(now - receipt["observed_through_epoch"], 1),
            "collection_age_s": round(now - receipt["completed_epoch"], 1),
            "note": "source_event: newest usage event the lake observed; "
            "collection: when the lake last completed",
        },
        "marts_manifest_sha256": hashlib.sha256(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "members": members,
        "mirror_members_verified": sorted(mirror_members) == sorted(members),
        "object_store": {
            k: v
            for k, v in store_receipt.items()
            if k in ("run_id", "manifest_sha256", "reused", "objects")
        },
        "rill": {"touched": False, "docker_used": False},
    }
    atomic_json(state / "publish-receipts" / f"{generation}-{int(now)}.json", publication)
    previous.update({"lake_run": lake_run, "generation": generation, "published_epoch": now})
    atomic_json(state_file, previous)
    say(f"done: {generation} published, mirrored, receipt written; accepted Rill untouched")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--receipt-file")
    parser.add_argument("--lake-file")
    parser.add_argument("--host", default=os.environ.get("HOST", "ProxMox.Dokku"))
    parser.add_argument(
        "--lake", default=os.environ.get("LAKE", "/var/lib/dokku/data/storage/dagster/lake.duckdb")
    )
    parser.add_argument(
        "--lake-receipt",
        default=os.environ.get(
            "RECEIPT", "/var/lib/dokku/data/storage/dagster/runtime/latest-complete.json"
        ),
    )
    parser.add_argument(
        "--state",
        default=os.environ.get("STATE", str(Path.home() / ".local/state/token-usage-lake")),
    )
    parser.add_argument("--base", default=os.environ.get("BASE", "dokku-minio/token-lake/marts"))
    args = parser.parse_args(argv)
    state = Path(args.state)
    state.mkdir(parents=True, exist_ok=True)
    transport = (
        FileTransport(args.receipt_file, args.lake_file)
        if args.receipt_file and args.lake_file
        else SshTransport(args.host, args.lake, args.lake_receipt)
    )
    with (state / "publish-live.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            say("another publisher holds publish-live.lock; not waiting")
            return EX_TEMPFAIL
        try:
            return publish_generation(args, transport, state)
        except Refused as error:
            say(f"REFUSING: {error}")
            return 1
        except (subprocess.SubprocessError, OSError, ValueError, KeyError) as error:
            say(f"REFUSING: {type(error).__name__}: {error}")
            return 1


if __name__ == "__main__":
    sys.exit(main())
