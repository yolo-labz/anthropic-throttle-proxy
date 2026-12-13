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
from publish_snapshot import CHECKPOINT_PARENT, FACTS, SnapshotDeferred, digest, validate_receipt
from snapshots import atomic_json

HERE = Path(__file__).resolve().parent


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
    try:
        with local.open("wb") as stream:
            remote(
                settings["host"],
                "sudo -n cat " + shlex.quote(str(source)),
                stdout=stream,
                timeout=180,
            )
        if local.stat().st_size != proof["bytes"] or digest(local) != proof["sha256"]:
            raise ValueError("checkpoint transfer digest mismatch")
    finally:
        remote(settings["host"], "sudo -n rm -- " + shlex.quote(str(source)), timeout=30)
        remote(settings["host"], "sudo -n rmdir -- " + shlex.quote(str(source.parent)), timeout=30)
    return local, proof


def verify_copy(source, receipt):
    validate_receipt(receipt)
    with duckdb.connect(
        str(source), read_only=True, config={"threads": 1, "memory_limit": "512MB"}
    ) as connection:
        actual = {name: connection.table(name).count("*").fetchall()[0][0] for name in FACTS}
        if actual != receipt["fact_counts"]:
            raise ValueError("checkpoint counts differ from producer receipt")
        watermark = connection.execute(
            "SELECT min(epoch(observed_through_brt) + 10800) FROM lake_watermark"
        ).fetchone()[0]
        if watermark != receipt["observed_through_epoch"]:
            raise ValueError("checkpoint watermark differs from producer receipt")
    return actual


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
    pointer = state / "publish-state.json"
    if not pointer.exists():
        return None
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
        return prior
    if receipt["completed_epoch"] <= old_proof["lake_completed_epoch"]:
        raise ValueError("publication would move backwards or ambiguously")
    if receipt["observed_through_epoch"] < old_proof["lake_observed_through_epoch"]:
        raise ValueError("publication would regress the source watermark")
    return None


def publish_locked(settings, dry_run=False):
    state = Path(settings["state"])
    warehouse = state / "warehouse-modeler"
    warehouse.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".publish-stage-", dir=warehouse) as temporary:
        stage = Path(temporary)
        copied, proof = acquire(settings, stage)
        receipt = validate_receipt(proof["receipt"])
        verify_copy(copied, receipt)
        prior = prior_generation(state, receipt, proof)
        if prior is not None:
            return {"state": "unchanged", "generation": prior["generation"]}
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
                marts.build(source, built, provenance=bound)
                verify_marts(built, bound)
                os.rename(built, destination)
        verified = objectstore.publish(destination, settings["base"], generation, deep=True)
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
                manifest = json.loads((destination / "manifest.json").read_text())
                objectstore.download(downloaded, settings["base"], generation, manifest=manifest)
                verify_marts(downloaded, bound)
                os.rename(downloaded, mirror)
        # Rill has a separate acceptance owner. Preserve its held input and running process.
        pointer = {
            "lake_run": receipt["run_id"],
            "generation": generation,
            "published_epoch": time.time(),
        }
        atomic_json(state / "publish-state.json", pointer)
        return {
            "state": "published",
            **pointer,
            "fact_counts": receipt["fact_counts"],
            "manifest_sha256": digest(destination / "manifest.json"),
            "source_sha256": proof["sha256"],
            "rill_activation": "unchanged",
        }


def publish(settings, dry_run=False):
    state = Path(settings["state"])
    state.mkdir(parents=True, exist_ok=True)
    with (state / "publish-live.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return publish_locked(settings, dry_run)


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
