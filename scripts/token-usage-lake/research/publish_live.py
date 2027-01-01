"""Run the existing marts publisher once, preserving producer proof and accepted pointers."""

import argparse
import asyncio
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import duckdb
import marts
import objectstore
import publish_retention
from publish_snapshot import (
    CHECKPOINT_PARENT,
    FACTS,
    PRODUCER_RECEIPT,
    SnapshotDeferred,
    digest,
    validate_receipt,
)
from snapshots import atomic_json

HERE = Path(__file__).resolve().parent

# A mismatched or torn checkpoint copy is retried a bounded number of times before the
# run defers (exit 75): the producer checkpoints only at close, so an exact copy often
# exists one attempt later. Every other failure still fails closed on first sight.
CHECKPOINT_ATTEMPTS = 3
CHECKPOINT_RETRY_DELAY_S = 20.0


class CheckpointMismatch(ValueError):
    """The copied checkpoint is not the exact production the receipt describes."""


async def execute_ssh(argv, *, input=None, text=False, capture_output=False, stdout=None, check):
    """Bound an explicit exec call and reap the SSH process on cancellation."""
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE if capture_output else stdout,
        stderr=asyncio.subprocess.PIPE,
    )
    payload = input.encode() if isinstance(input, str) else input
    try:
        output, error = await process.communicate(payload)
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.communicate()
        raise
    if text:
        output = output.decode() if output is not None else None
        error = error.decode() if error is not None else None
    result = subprocess.CompletedProcess(argv, process.returncode, output, error)
    if check:
        result.check_returncode()
    return result


def remote(host, command, *, check=True, timeout=180, **kwargs):
    # HOST is operator configuration; reject options and whitespace before SSH parsing.
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@:-]*", host):
        raise ValueError("invalid configured SSH host")
    ssh = shutil.which("ssh")
    if ssh is None or not Path(ssh).is_absolute():
        raise RuntimeError("the pinned SSH executable is unavailable")
    argv = [ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", host, command]

    # There is no local shell. Every variable path in the fixed remote commands is quoted.
    async def bounded():
        async with asyncio.timeout(timeout):
            return await execute_ssh(argv, check=check, **kwargs)

    return asyncio.run(bounded())


def acquire(settings, stage):
    helper = (HERE / "publish_snapshot.py").read_text()
    command = "sudo -n python3 - " + shlex.join(
        [settings["lake"], settings["receipt"], str(CHECKPOINT_PARENT)]
    )
    result = remote(
        settings["host"],
        command,
        input=helper,
        text=True,
        capture_output=True,
        timeout=180,
        check=False,
    )
    if result.returncode == 75:
        raise SnapshotDeferred("producer checkpoint is changing")
    if result.returncode:
        raise RuntimeError("producer checkpoint transfer refused: " + result.stderr[-300:])
    proof = json.loads(result.stdout)
    source = Path(proof["path"])
    if (
        source.name != "source.duckdb"
        or source.parent.parent != CHECKPOINT_PARENT
        or not re.fullmatch(r"token-marts-checkpoint-[A-Za-z0-9_-]+", source.parent.name)
    ):
        raise ValueError("unexpected remote checkpoint location")
    local = stage / "source.duckdb"
    receipt_source = source.parent / PRODUCER_RECEIPT
    try:
        for original, target, size, sha256 in (
            (source, local, proof["bytes"], proof["sha256"]),
            (
                receipt_source,
                stage / PRODUCER_RECEIPT,
                proof["receipt_bytes"],
                proof["receipt_sha256"],
            ),
        ):
            with target.open("wb") as stream:
                remote(
                    settings["host"],
                    "sudo -n cat " + shlex.quote(str(original)),
                    stdout=stream,
                    timeout=180,
                )
            if target.stat().st_size != size or digest(target) != sha256:
                raise CheckpointMismatch(f"checkpoint transfer digest mismatch: {target.name}")
    finally:
        remote(
            settings["host"],
            "sudo -n rm -- " + shlex.join([str(source), str(receipt_source)]),
            timeout=30,
        )
        remote(settings["host"], "sudo -n rmdir -- " + shlex.quote(str(source.parent)), timeout=30)
    return local, proof


def verify_copy(source, receipt):
    validate_receipt(receipt)
    with duckdb.connect(
        str(source), read_only=True, config={"threads": 1, "memory_limit": "512MB"}
    ) as connection:
        actual = {name: connection.table(name).count("*").fetchall()[0][0] for name in FACTS}
        if actual != receipt["fact_counts"]:
            raise CheckpointMismatch("checkpoint counts differ from producer receipt")
        watermark = connection.execute(
            "SELECT min(epoch(observed_through_brt) + 10800) FROM lake_watermark"
        ).fetchone()[0]
        if watermark != receipt["observed_through_epoch"]:
            raise CheckpointMismatch("checkpoint watermark differs from producer receipt")
    return actual


# Copy-time observations, not receipt-derived facts: recorded in the generation
# provenance, and excluded when a retained receipt is re-derived from the proof.
CHECKPOINT_BASIS = ("checkpoint_wal_present_at_copy", "checkpoint_lake_mtime_lag_s")


def provenance(receipt, proof):
    result = {
        "kind": "live_lake_copy",
        "lake_run_id": receipt["run_id"],
        "lake_accepted": receipt["accepted"],
        "lake_quality_status": receipt["data_quality"]["quality_status"],
        "lake_data_quality": receipt["data_quality"],
        "lake_fact_counts": receipt["fact_counts"],
        "lake_observed_through_epoch": receipt["observed_through_epoch"],
        "lake_completed_epoch": receipt["completed_epoch"],
        "producer_receipt_sha256": proof["receipt_sha256"],
        "producer_input_fingerprint": receipt["input_fingerprint"],
    }
    if "wal_present_at_copy" in proof:
        result["checkpoint_wal_present_at_copy"] = proof["wal_present_at_copy"]
        result["checkpoint_lake_mtime_lag_s"] = proof["lake_mtime_lag_s"]
    for key in (
        "version",
        "receipt_basis",
        "input_snapshot_sha256",
        "consumed_watermark_epoch",
        "collection_observed_through_epoch",
    ):
        if key in receipt:
            result["producer_" + key] = receipt[key]
    return result


def verify_marts(directory, expected=None):
    manifest = json.loads((directory / "manifest.json").read_text())
    if manifest.get("version") != 1 or set(manifest["tables"]) != {row[0] for row in marts.SOURCES}:
        raise ValueError("incomplete marts manifest")
    if expected is not None and manifest.get("provenance") != expected:
        raise ValueError("immutable generation has different producer proof")
    source_proof = manifest["provenance"]
    if source_proof["lake_accepted"] is not True:
        raise ValueError("generation is not accepted")
    if source_proof["lake_quality_status"] != "passed":
        raise ValueError("generation quality has not passed")
    retained = manifest.get("producer_receipt")
    if retained is None:
        # Existing accepted v1 generations remain readable; new promotions require the body.
        if expected is not None:
            raise ValueError("new generation is missing its original producer receipt")
    else:
        path = directory / PRODUCER_RECEIPT
        if not path.is_file() or path.is_symlink():
            raise ValueError("producer receipt is not a regular retained artifact")
        sha256, md5 = marts._digests(path)
        if (
            retained
            != {
                "file": PRODUCER_RECEIPT,
                "bytes": path.stat().st_size,
                "sha256": sha256,
                "md5": md5,
            }
            or sha256 != source_proof["producer_receipt_sha256"]
        ):
            raise ValueError("retained producer receipt digest mismatch")
        original = validate_receipt(json.loads(path.read_bytes()))
        rebuilt = provenance(original, {"receipt_sha256": sha256})
        if {k: v for k, v in rebuilt.items() if k not in CHECKPOINT_BASIS} != {
            k: v for k, v in source_proof.items() if k not in CHECKPOINT_BASIS
        }:
            raise ValueError("retained producer receipt differs from generation proof")
    for name, item in manifest["tables"].items():
        if not name.replace("_", "").isalnum():
            raise ValueError("invalid mart name")
        path = directory / (name + ".parquet")
        if path.stat().st_size != item["bytes"] or digest(path) != item["sha256"]:
            raise ValueError("mart digest mismatch")
        with duckdb.connect(":memory:") as connection:
            relation = connection.read_parquet(str(path))
            if (
                relation.count("*").fetchall()[0][0] != item["rows"]
                or relation.columns != item["columns"]
            ):
                raise ValueError("mart count or schema mismatch")
    return manifest


def prior_generation(state, receipt, proof):
    """Return an unchanged run or the verified predecessor for a forward promotion."""
    pointer = state / "publish-state.json"
    if not pointer.exists():
        return None, None
    prior = json.loads(pointer.read_text())
    old = verify_marts(state / "marts" / prior["generation"])
    old_proof = old["provenance"]
    if prior["lake_run"] != old_proof["lake_run_id"]:
        raise ValueError("accepted pointer differs from immutable generation")
    if receipt["run_id"] == prior["lake_run"]:
        checks = {
            "lake_completed_epoch": receipt["completed_epoch"],
            "lake_observed_through_epoch": receipt["observed_through_epoch"],
            "lake_fact_counts": receipt["fact_counts"],
            "lake_data_quality": receipt["data_quality"],
        }
        if (
            any(old_proof.get(key) != value for key, value in checks.items())
            or old["source"]["sha256"] != proof["sha256"]
            or old_proof.get("producer_receipt_sha256", proof["receipt_sha256"])
            != proof["receipt_sha256"]
        ):
            raise ValueError("producer reused a run identity")
        return prior, None
    if receipt["completed_epoch"] <= old_proof["lake_completed_epoch"]:
        raise ValueError("publication would move backwards or ambiguously")
    if receipt["observed_through_epoch"] < old_proof["lake_observed_through_epoch"]:
        raise ValueError("publication would regress the source watermark")
    return None, objectstore.pointer_bytes(prior["generation"], old)


def publish_locked(settings, dry_run=False):
    state = Path(settings["state"])
    warehouse = state / "warehouse-modeler"
    warehouse.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".publish-stage-", dir=warehouse) as temporary:
        stage = Path(temporary)
        for attempt in range(1, CHECKPOINT_ATTEMPTS + 1):
            try:
                copied, proof = acquire(settings, stage)
                receipt_path = stage / PRODUCER_RECEIPT
                if (
                    receipt_path.stat().st_size != proof["receipt_bytes"]
                    or digest(receipt_path) != proof["receipt_sha256"]
                ):
                    raise CheckpointMismatch("copied producer receipt digest mismatch")
                receipt = validate_receipt(json.loads(receipt_path.read_bytes()))
                if receipt != proof["receipt"]:
                    raise CheckpointMismatch(
                        "copied producer receipt differs from checkpoint proof"
                    )
                verify_copy(copied, receipt)
                break
            except (SnapshotDeferred, CheckpointMismatch) as error:
                if attempt == CHECKPOINT_ATTEMPTS:
                    raise SnapshotDeferred(
                        f"checkpoint not exact after {CHECKPOINT_ATTEMPTS} attempts: {error}"
                    ) from error
                time.sleep(CHECKPOINT_RETRY_DELAY_S)
        unchanged, predecessor = prior_generation(state, receipt, proof)
        if unchanged is not None:
            return {"state": "unchanged", "generation": unchanged["generation"]}
        generation = "lake-" + receipt["run_id"][:8]
        if dry_run:
            return {
                "state": "verified",
                "generation": generation,
                "fact_counts": receipt["fact_counts"],
                "published": False,
            }
        bound = provenance(receipt, proof)
        destination = state / "marts" / generation
        source = warehouse / ("lake-" + generation + ".duckdb")
        destination.parent.mkdir(exist_ok=True)
        if source.exists():
            if digest(source) != proof["sha256"]:
                raise ValueError("immutable warehouse copy differs")
        else:
            os.rename(copied, source)
        if destination.exists():
            manifest = verify_marts(destination, bound)
            if manifest["source"]["sha256"] != proof["sha256"]:
                raise ValueError("immutable mart source differs")
        else:
            with tempfile.TemporaryDirectory(
                prefix=".marts-stage-", dir=destination.parent
            ) as temporary_marts:
                built = Path(temporary_marts) / "marts"
                manifest = marts.build(source, built, provenance=bound)
                retained = built / PRODUCER_RECEIPT
                shutil.copyfile(receipt_path, retained)
                sha256, md5 = marts._digests(retained)
                manifest["producer_receipt"] = {
                    "file": PRODUCER_RECEIPT,
                    "bytes": retained.stat().st_size,
                    "sha256": sha256,
                    "md5": md5,
                }
                atomic_json(built / "manifest.json", manifest)
                verify_marts(built, bound)
                os.rename(built, destination)
        verified = objectstore.publish(
            destination, settings["base"], generation, deep=True, previous=predecessor
        )
        if verified.get("verified") is not True:
            raise ValueError("object store did not verify publication")
        mirror = state / "mirror" / generation
        mirror.parent.mkdir(exist_ok=True)
        if mirror.exists():
            verify_marts(mirror, bound)
        else:
            with tempfile.TemporaryDirectory(
                prefix=".mirror-stage-", dir=mirror.parent
            ) as temporary_mirror:
                downloaded = Path(temporary_mirror) / "mirror"
                objectstore.download(downloaded, settings["base"], generation, manifest=manifest)
                verify_marts(downloaded, bound)
                os.rename(downloaded, mirror)
        # Rill has a separate acceptance owner. Preserve its held input and running process.
        pointer = {
            "lake_run": receipt["run_id"],
            "generation": generation,
            "published_epoch": time.time(),
        }
        # The local lock does not exclude a remote writer during mirror verification.
        objectstore.verify_latest(settings["base"], generation, manifest)
        atomic_json(state / "publish-state.json", pointer)
        return {
            "state": "published",
            **pointer,
            "fact_counts": receipt["fact_counts"],
            "manifest_sha256": digest(destination / "manifest.json"),
            "source_sha256": proof["sha256"],
            "producer_receipt_path": str(destination / PRODUCER_RECEIPT),
            "producer_receipt_sha256": proof["receipt_sha256"],
            "rill_activation": "unchanged",
        }


def publish(settings, dry_run=False):
    state = Path(settings["state"])
    state.mkdir(parents=True, exist_ok=True)
    with (state / "publish-live.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = publish_locked(settings, dry_run)
        if not dry_run and os.path.lexists(state / "publish-retention-pins.json"):
            try:
                result["retention"] = publish_retention.prune(state, result, time.time())
            except (KeyError, OSError, TypeError, ValueError) as error:
                # Publication is already committed. Report the local cache fault
                # without turning an accepted generation into a failed publish.
                result["retention"] = {"state": "blocked", "reason": str(error)}
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    settings = {
        "host": os.environ.get("HOST", "ProxMox.Dokku"),
        "lake": os.environ.get("LAKE", "/var/lib/dokku/data/storage/dagster/lake.duckdb"),
        "receipt": os.environ.get(
            "RECEIPT", "/var/lib/dokku/data/storage/dagster/runtime/latest-complete.json"
        ),
        "state": os.environ.get("STATE", str(Path.home() / ".local/state/token-usage-lake")),
        "base": os.environ.get("BASE", objectstore.DEFAULT_BASE),
    }
    try:
        result = publish(settings, args.dry_run)
    except SnapshotDeferred as error:
        print(json.dumps({"state": "deferred", "reason": str(error), "pointer": "unchanged"}))
        return 75
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
