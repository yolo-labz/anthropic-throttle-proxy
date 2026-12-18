"""Copy a closed, receipt-bound producer checkpoint without opening its database."""

import hashlib
import json
import math
import shutil
import tempfile
import uuid
from pathlib import Path

# mkdtemp creates a fresh mode-0700 directory below the standard temporary parent.
CHECKPOINT_PARENT = Path(tempfile.gettempdir())
FACTS = ("calls", "requests", "tasks", "tool_invocations")
PRODUCER_RECEIPT = "producer-receipt.json"


class SnapshotDeferred(RuntimeError):
    """The producer has not exposed a stable closed checkpoint."""


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_receipt(receipt):
    if receipt.get("accepted") is not True:
        raise ValueError("producer has not accepted the run")
    quality = receipt.get("data_quality")
    if not isinstance(quality, dict) or quality.get("quality_status") != "passed":
        raise ValueError("producer quality has not passed")
    run = receipt.get("run_id")
    if not isinstance(run, str) or len(run) != 36 or str(uuid.UUID(run)) != run:
        raise ValueError("invalid producer run")
    for key in ("completed_epoch", "observed_through_epoch"):
        value = receipt.get(key)
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError("invalid producer epoch")
    counts = receipt.get("fact_counts")
    if not isinstance(counts, dict) or set(counts) != set(FACTS):
        raise ValueError("unexpected producer fact contract")
    if any(type(value) is not int or value < 0 for value in counts.values()):
        raise ValueError("invalid producer count")
    if not isinstance(receipt.get("input_fingerprint"), str) or not receipt["input_fingerprint"]:
        raise ValueError("missing producer input fingerprint")
    return receipt


def identity(path):
    stat = Path(path).stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def copy_checkpoint(lake, receipt_path, parent=None):
    """Copy a receipt-bound producer checkpoint and prove the copy exact, WAL or not.

    The pre-refusal on a live WAL or a lake mtime after the receipt defers on every
    real attempt (the writer checkpoints only at close). Exactness is proved after
    the copy instead: the lake identity and the receipt bytes must be unchanged,
    and the caller's verify_copy compares the copied counts and watermark with the
    receipt. A copy that lacks rows still in the WAL fails that comparison.
    """
    lake, receipt_path = Path(lake), Path(receipt_path)
    receipt_bytes = receipt_path.read_bytes()
    receipt = validate_receipt(json.loads(receipt_bytes))
    wal = lake.with_suffix(lake.suffix + ".wal")
    before = identity(lake)
    directory = Path(tempfile.mkdtemp(prefix="token-marts-checkpoint-", dir=parent))
    try:
        if shutil.disk_usage(directory).free < max(512 * 1024**2, before[1] * 2):
            raise OSError("insufficient checkpoint disk headroom")
        copied = directory / "source.duckdb"
        shutil.copyfile(lake, copied)
        if identity(lake) != before or receipt_path.read_bytes() != receipt_bytes:
            raise SnapshotDeferred("producer changed during checkpoint copy")
        (directory / PRODUCER_RECEIPT).write_bytes(receipt_bytes)
        return {
            "path": str(copied),
            "sha256": digest(copied),
            "bytes": copied.stat().st_size,
            "receipt": receipt,
            "receipt_sha256": hashlib.sha256(receipt_bytes).hexdigest(),
            "receipt_bytes": len(receipt_bytes),
            # Checkpoint basis: what the source looked like when the exact copy was taken.
            "wal_present_at_copy": wal.exists(),
            "lake_mtime_lag_s": round(before[2] / 1e9 - receipt["completed_epoch"], 3),
        }
    except BaseException:
        shutil.rmtree(directory)
        raise


if __name__ == "__main__":
    import sys

    try:
        print(
            json.dumps(
                copy_checkpoint(sys.argv[1], sys.argv[2], parent=sys.argv[3]), sort_keys=True
            )
        )
    except SnapshotDeferred as error:
        print(json.dumps({"deferred": str(error)}))
        sys.exit(75)
