"""Real file and database falsifiers for the recovered existing publisher."""

import asyncio
import copy
import fcntl
import io
import json
import os
import runpy
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import duckdb
import publish_live as publisher
import publish_snapshot as snapshot

RUN_A = "aaaaaaaa-0000-4000-8000-000000000001"
RUN_B = "bbbbbbbb-0000-4000-8000-000000000002"


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "lake.duckdb"
        with duckdb.connect(str(self.db)) as con:
            for table in (
                "calls",
                "tool_invocations",
                "meter_hourly",
                "points_hourly",
                "tool_use",
                "limit_state",
            ):
                con.execute(f"CREATE TABLE {table} AS SELECT 1::INTEGER AS n")
            con.execute("CREATE TABLE requests(account VARCHAR)")
            con.execute("INSERT INTO requests VALUES ('fixture')")
            con.execute("CREATE TABLE tasks(effort VARCHAR)")
            con.execute("INSERT INTO tasks VALUES ('fixture')")
            con.execute("CREATE TABLE lake_watermark(observed_through_brt TIMESTAMP)")
            con.execute("INSERT INTO lake_watermark VALUES (TIMESTAMP '2026-12-12 20:00:00')")
            self.boundary = con.execute(
                "SELECT epoch(observed_through_brt)+10800 FROM lake_watermark"
            ).fetchone()[0]
        self.receipt = {
            "version": 3,
            "run_id": RUN_A,
            "accepted": True,
            "completed_epoch": time.time(),
            "observed_through_epoch": self.boundary,
            "input_fingerprint": "sha256:fixture",
            "data_quality": {"quality_status": "passed", "source_freshness_1200": False},
            "fact_counts": dict.fromkeys(snapshot.FACTS, 1),
        }
        self.receipt_path = self.root / "receipt.json"
        self.save_receipt()
        self.state = self.root / "state"
        self.settings = {"state": str(self.state), "base": "fixture/bucket/marts"}
        self.uploads = []
        self.store = self.root / "remote"
        self.store.mkdir()
        self.addCleanup(patch.stopall)
        patch.object(publisher, "acquire", self.acquire).start()
        patch.object(publisher.objectstore, "publish", self.upload).start()
        patch.object(publisher.objectstore, "download", self.download).start()

    def save_receipt(self):
        self.receipt_path.write_text(json.dumps(self.receipt, sort_keys=True))

    def acquire(self, settings, stage):
        proof = snapshot.copy_checkpoint(self.db, self.receipt_path, parent=self.root)
        remote = Path(proof["path"])
        copied = stage / "source.duckdb"
        shutil.copyfile(remote, copied)
        shutil.rmtree(remote.parent)
        return copied, proof

    def upload(self, directory, base, generation, deep):
        self.assertTrue(deep)
        target = self.store / generation
        if not target.exists():
            shutil.copytree(directory, target)
        self.uploads.append(generation)
        return {"verified": True}

    def download(self, target, base, generation, manifest):
        shutil.copytree(self.store / generation, target)
        return {"verified": True}

    def first_publish(self):
        result = publisher.publish(self.settings)
        self.assertEqual(result["state"], "published")
        self.pointer = (self.state / "publish-state.json").read_bytes()
        self.old_manifest = (self.state / "marts/lake-aaaaaaaa/manifest.json").read_bytes()

    def next_receipt(self):
        self.receipt["run_id"] = RUN_B
        self.receipt["completed_epoch"] += 10
        self.save_receipt()

    def assert_prior(self):
        self.assertEqual((self.state / "publish-state.json").read_bytes(), self.pointer)
        self.assertEqual(
            (self.state / "marts/lake-aaaaaaaa/manifest.json").read_bytes(), self.old_manifest
        )

    def test_verified_publication_preserves_source_flags_and_rill(self):
        held = self.root / "held-rill"
        held.write_text("held")
        with patch.dict(os.environ, {"RILL": str(held)}):
            self.first_publish()
        manifest = json.loads(self.old_manifest)
        self.assertEqual(len(manifest["tables"]), 9)
        self.assertFalse(manifest["provenance"]["lake_data_quality"]["source_freshness_1200"])
        self.assertEqual(held.read_text(), "held")
        self.assertEqual(self.uploads, ["lake-aaaaaaaa"])

    def test_same_run_is_idempotent(self):
        self.first_publish()
        self.assertEqual(publisher.publish(self.settings)["state"], "unchanged")
        self.assert_prior()
        self.assertEqual(len(self.uploads), 1)

    def test_same_run_changed_proof_is_refused(self):
        self.first_publish()
        self.receipt["input_fingerprint"] = "sha256:changed"
        self.save_receipt()
        with self.assertRaisesRegex(ValueError, "reused a run"):
            publisher.publish(self.settings)
        self.assert_prior()

    def test_dry_run_publishes_nothing(self):
        result = publisher.publish(self.settings, dry_run=True)
        self.assertEqual(result["state"], "verified")
        self.assertFalse((self.state / "publish-state.json").exists())
        self.assertFalse(self.uploads)

    def test_rejected_receipt_preserves_prior(self):
        self.first_publish()
        for key, value in (
            ("accepted", False),
            ("accepted", 1),
            ("data_quality", {"quality_status": "failed"}),
        ):
            with self.subTest(key=key, value=value):
                self.next_receipt()
                old = copy.deepcopy(self.receipt)
                self.receipt[key] = value
                self.save_receipt()
                with self.assertRaises(ValueError):
                    publisher.publish(self.settings)
                self.assert_prior()
                self.receipt = old
        self.assertEqual(len(self.uploads), 1)

    def test_wrong_count_and_watermark_preserve_prior(self):
        self.first_publish()
        self.next_receipt()
        self.receipt["fact_counts"]["calls"] = 2
        self.save_receipt()
        with self.assertRaisesRegex(ValueError, "counts"):
            publisher.publish(self.settings)
        self.receipt["fact_counts"]["calls"] = 1
        self.receipt["observed_through_epoch"] -= 1
        self.save_receipt()
        with self.assertRaisesRegex(ValueError, "watermark"):
            publisher.publish(self.settings)
        self.assert_prior()

    def test_active_wal_defers_without_publication(self):
        self.first_publish()
        self.next_receipt()
        self.db.with_suffix(".duckdb.wal").write_text("fixture")
        with self.assertRaises(snapshot.SnapshotDeferred):
            publisher.publish(self.settings)
        self.assert_prior()

    def assert_checkpoint_race_refused(self, change):
        original = snapshot.shutil.copyfile

        def race(source, target):
            result = original(source, target)
            change()
            return result

        with patch.object(snapshot.shutil, "copyfile", race):
            with self.assertRaises(snapshot.SnapshotDeferred):
                snapshot.copy_checkpoint(self.db, self.receipt_path, parent=self.root)
        self.assertFalse(list(self.root.glob("token-marts-checkpoint-*")))

    def test_copy_race_is_rejected_and_stage_removed(self):
        def change_database():
            stamp = self.db.stat()
            os.utime(self.db, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1000000000))

        self.assert_checkpoint_race_refused(change_database)

    def test_changed_receipt_during_copy_is_rejected(self):
        self.assert_checkpoint_race_refused(self.next_receipt)

    def assert_publication_recovers(self, operation, error, message, **replacement):
        self.first_publish()
        self.next_receipt()
        with patch.object(publisher.objectstore, operation, **replacement):
            with self.assertRaisesRegex(error, message):
                publisher.publish(self.settings)
        self.assert_prior()
        self.assertEqual(publisher.publish(self.settings)["state"], "published")

    def test_remote_verification_failure_preserves_prior(self):
        self.assert_publication_recovers(
            "publish", ValueError, "verify", return_value={"verified": False}
        )

    def test_download_failure_preserves_prior_and_retry_recovers(self):
        self.assert_publication_recovers(
            "download", OSError, "fixture", side_effect=OSError("fixture")
        )

    def test_backward_or_ambiguous_run_refused(self):
        self.first_publish()
        self.receipt["run_id"] = RUN_B
        self.save_receipt()
        with self.assertRaisesRegex(ValueError, "backwards"):
            publisher.publish(self.settings)
        self.assert_prior()

    def test_generation_collision_refused(self):
        self.first_publish()
        self.receipt["run_id"] = "aaaaaaaa-0000-4000-8000-000000000003"
        self.receipt["completed_epoch"] += 10
        self.save_receipt()
        with self.assertRaisesRegex(ValueError, "different producer"):
            publisher.publish(self.settings)
        self.assert_prior()

    def test_bad_published_member_refuses_pointer_reuse(self):
        self.first_publish()
        p = self.state / "marts/lake-aaaaaaaa/fact_calls.parquet"
        p.write_bytes(b"fixture tamper")
        with self.assertRaisesRegex(ValueError, "digest"):
            publisher.publish(self.settings)
        self.assertEqual((self.state / "publish-state.json").read_bytes(), self.pointer)

    def test_newer_run_cannot_regress_observed_watermark(self):
        self.first_publish()
        self.next_receipt()
        with duckdb.connect(str(self.db)) as connection:
            connection.execute(
                "UPDATE lake_watermark SET observed_through_brt = "
                "observed_through_brt - interval 1 day"
            )
        self.receipt["observed_through_epoch"] -= 86400
        self.save_receipt()
        with self.assertRaisesRegex(ValueError, "regress the source watermark"):
            publisher.publish(self.settings)
        self.assert_prior()

    def test_checkpoint_cli_uses_explicit_parent_despite_remote_temp_environment(self):
        chosen = self.root / "chosen-checkpoint-parent"
        remote_default = self.root / "other-remote-temp"
        chosen.mkdir()
        remote_default.mkdir()
        output = io.StringIO()
        arguments = [snapshot.__file__, str(self.db), str(self.receipt_path), str(chosen)]
        with (
            patch.object(sys, "argv", arguments),
            patch.object(tempfile, "tempdir", str(remote_default)),
            redirect_stdout(output),
        ):
            runpy.run_path(snapshot.__file__, run_name="__main__")
        proof = json.loads(output.getvalue())
        self.assertEqual(Path(proof["path"]).parent.parent, chosen)
        self.assertEqual(proof["sha256"], snapshot.digest(self.db))
        self.assertFalse(list(remote_default.iterdir()))

    def test_publication_works_across_destination_filesystems(self):
        # Secure random directories on Linux shared memory exercise real EXDEV boundaries.
        memory_parent = Path("/dev") / "shm"
        self.assertTrue(memory_parent.is_dir())
        self.assertNotEqual(memory_parent.stat().st_dev, self.root.stat().st_dev)
        for component in ("warehouse-modeler", "marts", "mirror"):
            with (
                self.subTest(component=component),
                tempfile.TemporaryDirectory(
                    prefix="publisher-filesystem-", dir=memory_parent
                ) as alternate,
            ):
                self.state = self.root / ("state-" + component)
                self.state.mkdir()
                self.settings["state"] = str(self.state)
                (self.state / component).symlink_to(alternate, target_is_directory=True)
                self.store = self.root / ("store-" + component)
                self.store.mkdir()
                self.uploads.clear()
                self.first_publish()
                self.assertEqual(self.uploads, ["lake-aaaaaaaa"])
                self.assertEqual(len(json.loads(self.old_manifest)["tables"]), 9)

    def test_existing_publish_lock_is_exclusive(self):
        self.state.mkdir()
        with (self.state / "publish-live.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                publisher.publish(self.settings)
        self.assertFalse(self.uploads)


class TransportTests(unittest.TestCase):
    def test_host_cannot_be_an_ssh_option_or_shell_fragment(self):
        for host in ("-oProxyCommand=bad", "host name", "host;command"):
            with self.subTest(host=host), patch.object(publisher.subprocess, "run") as run:
                with self.assertRaisesRegex(ValueError, "SSH host"):
                    publisher.remote(host, "true")
                run.assert_not_called()

    def test_ssh_timeout_kills_and_reaps_the_process(self):
        class WaitingProcess:
            returncode = None

            async def communicate(self, payload=None):
                if self.returncode is not None:
                    return b"", b""
                await asyncio.sleep(30)

            def kill(self):
                self.returncode = -9

        process = WaitingProcess()
        with patch.object(publisher.asyncio, "create_subprocess_exec", return_value=process):
            with self.assertRaises(TimeoutError):
                asyncio.run(asyncio.wait_for(publisher.execute_ssh(["fixture"], check=True), 0.001))
        self.assertEqual(process.returncode, -9)

    def test_ssh_completed_output_preserves_deferred_exit(self):
        process = SimpleNamespace(
            returncode=75, communicate=AsyncMock(return_value=(b"deferred", b""))
        )
        with patch.object(publisher.asyncio, "create_subprocess_exec", return_value=process):
            result = asyncio.run(publisher.execute_ssh(["fixture"], text=True, check=False))
        self.assertEqual((result.returncode, result.stdout), (75, "deferred"))

    def test_remote_cleanup_cannot_escape_own_temporary_directory(self):
        settings = {"host": "fixture", "lake": "/lake", "receipt": "/receipt"}
        for path in (
            "/etc/token-marts-checkpoint-forged/source.duckdb",
            str(
                snapshot.CHECKPOINT_PARENT / "token-marts-checkpoint-owned" / ".." / "source.duckdb"
            ),
            "token-marts-checkpoint-relative/source.duckdb",
        ):
            response = SimpleNamespace(returncode=0, stdout=json.dumps({"path": path}))
            with (
                self.subTest(path=path),
                patch.object(publisher, "remote", return_value=response) as remote,
            ):
                with self.assertRaisesRegex(ValueError, "checkpoint location"):
                    publisher.acquire(settings, Path("/unused"))
                self.assertEqual(remote.call_count, 1)


if __name__ == "__main__":
    unittest.main()
