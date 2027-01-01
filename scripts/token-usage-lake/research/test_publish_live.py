"""Real file and database falsifiers for the recovered existing publisher."""

import asyncio
import copy
import fcntl
import hashlib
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
import s3client

RUN_A = "aaaaaaaa-0000-4000-8000-000000000001"
RUN_B = "bbbbbbbb-0000-4000-8000-000000000002"


class PublisherTests(unittest.TestCase):
    def setUp(self):
        # CI runners use umask 0002; the publisher refuses files that a group can write.
        self.addCleanup(os.umask, os.umask(0o022))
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
        self.calls = []
        self.on_request = None
        self.client = s3client.Store("fixture", "", "")
        self.client._connection = self.connection
        self.addCleanup(patch.stopall)
        patch.object(publisher, "acquire", self.acquire).start()
        patch.object(publisher.objectstore, "store", return_value=self.client).start()
        self.publish_marts = publisher.objectstore.publish
        patch.object(publisher.objectstore, "publish", self.upload).start()

    def save_receipt(self):
        self.receipt_path.write_text(json.dumps(self.receipt, sort_keys=True))

    def acquire(self, settings, stage):
        proof = snapshot.copy_checkpoint(self.db, self.receipt_path, parent=self.root)
        remote = Path(proof["path"])
        copied = stage / "source.duckdb"
        shutil.copyfile(remote, copied)
        shutil.copyfile(
            remote.parent / snapshot.PRODUCER_RECEIPT, stage / snapshot.PRODUCER_RECEIPT
        )
        shutil.rmtree(remote.parent)
        return copied, proof

    def upload(self, directory, base, generation, deep, **kwargs):
        self.assertTrue(deep)
        self.uploads.append(generation)
        return self.publish_marts(directory, base, generation, deep=deep, **kwargs)

    @staticmethod
    def etag(path):
        return '"' + hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest() + '"'

    def connection(self):
        # Keep the real request and signing paths. Only the HTTP connection is synthetic.
        def send(method, uri, body, headers):
            self.assertTrue(uri.startswith("/bucket/marts/"))
            path = self.store / uri.removeprefix("/bucket/marts/")
            for name in ("if-match", "if-none-match"):
                if name in headers:
                    self.assertIn(f";{name};", headers["Authorization"])
            status, metadata, payload = self.respond(method, path, body, headers)
            conn.getresponse = lambda: SimpleNamespace(
                status=status, getheaders=metadata.items, read=lambda: payload
            )

        conn = SimpleNamespace(request=send, close=lambda: None)
        return conn

    def respond(self, method, path, body, headers):
        self.calls.append((method, path))
        if self.on_request:
            self.on_request(method, path)
        if method == "DELETE":
            path.unlink(missing_ok=True)
            return 204, {}, b""
        if method == "PUT":
            if headers.get("if-none-match") == "*" and path.exists():
                return 412, {}, b""
            if "if-match" in headers and (
                not path.exists() or self.etag(path) != headers["if-match"]
            ):
                return 412, {}, b""
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(body)
        if not path.exists():
            return 404, {}, b""
        metadata = {"Content-Length": str(path.stat().st_size), "ETag": self.etag(path)}
        return 200, metadata, path.read_bytes() if method == "GET" else b""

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

    def test_original_receipt_bytes_survive_publication_and_mirror(self):
        original = b"\n  " + json.dumps(self.receipt, indent=3).encode() + b"\n\n"
        self.receipt_path.write_bytes(original)
        self.first_publish()
        manifest = json.loads(self.old_manifest)
        for directory in (
            self.state / "marts/lake-aaaaaaaa",
            self.store / "lake-aaaaaaaa",
            self.state / "mirror/lake-aaaaaaaa",
        ):
            with self.subTest(directory=directory):
                retained = directory / snapshot.PRODUCER_RECEIPT
                self.assertEqual(retained.read_bytes(), original)
                self.assertEqual(snapshot.digest(retained), manifest["producer_receipt"]["sha256"])
        self.assertEqual(manifest["producer_receipt"]["bytes"], len(original))
        self.assertEqual(
            manifest["producer_receipt"]["sha256"],
            manifest["provenance"]["producer_receipt_sha256"],
        )
        self.assertFalse(list((self.state / "warehouse-modeler").glob(".publish-stage-*")))

    def test_retention_records_only_after_acceptance(self):
        self.state.mkdir()
        (self.state / "publish-retention-pins.json").write_text("[]")
        registry = self.state / "publish-retention-managed.json"
        publisher.publish(self.settings, dry_run=True)
        self.assertFalse(registry.exists())
        with patch.object(publisher.objectstore, "publish", return_value={"verified": False}):
            with self.assertRaisesRegex(ValueError, "did not verify"):
                publisher.publish(self.settings)
        self.assertFalse(registry.exists())
        self.first_publish()
        self.assertEqual(set(json.loads(registry.read_text())), {"lake-aaaaaaaa"})

    def test_bad_retention_config_does_not_undo_committed_publication(self):
        self.state.mkdir()
        (self.state / "publish-retention-pins.json").write_text("{}")
        result = publisher.publish(self.settings)
        self.assertEqual(result["state"], "published")
        self.assertEqual(result["retention"]["state"], "blocked")
        self.assertEqual(
            json.loads((self.state / "publish-state.json").read_text())["generation"],
            "lake-aaaaaaaa",
        )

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

    def test_changed_checkpoint_receipt_object_is_refused(self):
        acquire = self.acquire

        def changed(settings, stage):
            copied, proof = acquire(settings, stage)
            proof["receipt"]["run_id"] = RUN_B
            return copied, proof

        with patch.object(publisher, "acquire", changed):
            with self.assertRaisesRegex(snapshot.SnapshotDeferred, "3 attempts"):
                publisher.publish(self.settings)
        self.assertFalse((self.state / "publish-state.json").exists())
        self.assertFalse(self.uploads)

    def test_legacy_accepted_generation_is_not_backfilled(self):
        self.first_publish()
        directory = self.state / "marts/lake-aaaaaaaa"
        manifest = json.loads(self.old_manifest)
        del manifest["producer_receipt"]
        (directory / "manifest.json").write_text(json.dumps(manifest))
        (directory / snapshot.PRODUCER_RECEIPT).unlink()
        legacy_manifest = (directory / "manifest.json").read_bytes()
        self.assertEqual(publisher.publish(self.settings)["state"], "unchanged")
        self.assertEqual((directory / "manifest.json").read_bytes(), legacy_manifest)
        self.assertFalse((directory / snapshot.PRODUCER_RECEIPT).exists())
        self.assertEqual((self.state / "publish-state.json").read_bytes(), self.pointer)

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

    def _mismatch_then_deferred(self, message, mutate):
        self.next_receipt()
        old = copy.deepcopy(self.receipt)
        mutate(self.receipt)
        self.save_receipt()
        verify = publisher.verify_copy
        attempts = []

        def counting(source, receipt, verify=verify, attempts=attempts):
            attempts.append(1)
            return verify(source, receipt)

        sleeps = []
        with (
            patch.object(publisher, "verify_copy", counting),
            patch("time.sleep", sleeps.append),
        ):
            with self.assertRaisesRegex(snapshot.SnapshotDeferred, message):
                publisher.publish(self.settings)
        self.assertEqual(len(attempts), publisher.CHECKPOINT_ATTEMPTS)
        self.assertEqual(
            sleeps,
            [publisher.CHECKPOINT_RETRY_DELAY_S] * (publisher.CHECKPOINT_ATTEMPTS - 1),
        )
        self.assert_prior()
        self.receipt = old

    def test_wrong_count_and_watermark_preserve_prior(self):
        self.first_publish()
        self._mismatch_then_deferred(
            "counts", lambda receipt: receipt["fact_counts"].update(calls=2)
        )
        self._mismatch_then_deferred(
            "watermark",
            lambda receipt: receipt.update(
                observed_through_epoch=receipt["observed_through_epoch"] - 1
            ),
        )

    def test_active_wal_with_exact_counts_publishes_and_records_the_basis(self):
        self.first_publish()
        self.next_receipt()
        self.db.with_suffix(".duckdb.wal").write_text("fixture")
        result = publisher.publish(self.settings)
        self.assertEqual(result["state"], "published")
        manifest = json.loads((self.state / "marts/lake-bbbbbbbb/manifest.json").read_text())
        self.assertTrue(manifest["provenance"]["checkpoint_wal_present_at_copy"])
        self.assertIsInstance(manifest["provenance"]["checkpoint_lake_mtime_lag_s"], float)
        self.assertEqual(
            json.loads((self.state / "publish-state.json").read_text())["lake_run"], RUN_B
        )
        self.assertEqual(
            (self.state / "marts/lake-aaaaaaaa/manifest.json").read_bytes(), self.old_manifest
        )

    def test_lake_mtime_after_receipt_epoch_publishes_and_records_the_lag(self):
        self.receipt["completed_epoch"] = self.db.stat().st_mtime - 140
        self.save_receipt()
        result = publisher.publish(self.settings)
        self.assertEqual(result["state"], "published")
        manifest = json.loads((self.state / "marts/lake-aaaaaaaa/manifest.json").read_text())
        lag = manifest["provenance"]["checkpoint_lake_mtime_lag_s"]
        self.assertFalse(manifest["provenance"]["checkpoint_wal_present_at_copy"])
        self.assertGreaterEqual(lag, 139)
        self.assertLessEqual(lag, 141)

    def test_torn_checkpoint_copy_is_retried_before_deferring(self):
        self.first_publish()
        self.next_receipt()
        acquire = self.acquire
        attempts = []

        def torn(settings, stage):
            attempts.append(1)
            if len(attempts) == 1:
                raise snapshot.SnapshotDeferred("producer changed during checkpoint copy")
            return acquire(settings, stage)

        sleeps = []
        with patch.object(publisher, "acquire", torn), patch("time.sleep", sleeps.append):
            self.assertEqual(publisher.publish(self.settings)["state"], "published")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(sleeps, [publisher.CHECKPOINT_RETRY_DELAY_S])
        self.assertEqual(
            json.loads((self.state / "publish-state.json").read_text())["lake_run"], RUN_B
        )

    def test_persistent_torn_copy_defers_with_pointer_untouched(self):
        self.first_publish()
        self.next_receipt()
        attempts = []

        def torn(settings, stage):
            attempts.append(1)
            raise snapshot.SnapshotDeferred("producer changed during checkpoint copy")

        sleeps = []
        with patch.object(publisher, "acquire", torn), patch("time.sleep", sleeps.append):
            with self.assertRaisesRegex(snapshot.SnapshotDeferred, "3 attempts"):
                publisher.publish(self.settings)
        self.assertEqual(len(attempts), publisher.CHECKPOINT_ATTEMPTS)
        self.assertEqual(
            sleeps, [publisher.CHECKPOINT_RETRY_DELAY_S] * (publisher.CHECKPOINT_ATTEMPTS - 1)
        )
        self.assert_prior()
        self.assertFalse((self.state / "marts/lake-bbbbbbbb").exists())

    def test_main_deferred_checkpoint_exits_75_without_touching_the_pointer(self):
        self.first_publish()
        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["publish_live.py"]),
            patch.object(publisher, "publish", side_effect=snapshot.SnapshotDeferred("fixture")),
            redirect_stdout(output),
        ):
            self.assertEqual(publisher.main(), 75)
        self.assertEqual(json.loads(output.getvalue())["state"], "deferred")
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

    def prepare_promotion(self):
        self.state.mkdir()
        (self.state / "publish-retention-pins.json").write_text("[]")
        self.first_publish()
        self.registry = self.state / "publish-retention-managed.json"
        self.managed = self.registry.read_bytes()
        self.latest = self.store / "latest.json"
        self.previous = self.latest.read_bytes()
        self.remote = self.store / "lake-bbbbbbbb"
        self.next_receipt()
        self.calls.clear()

    def assert_held(self):
        self.assert_prior()
        self.assertEqual(self.registry.read_bytes(), self.managed)
        self.assertFalse(any(method in ("PUT", "DELETE") for method, _ in self.calls))

    def interrupt_pointer(self):
        def stop(method, path):
            if (method, path) == ("PUT", self.latest):
                raise KeyboardInterrupt

        self.on_request = stop
        with self.assertRaises(KeyboardInterrupt):
            publisher.publish(self.settings)
        self.on_request = None
        self.assertTrue((self.remote / "manifest.json").exists())
        self.assert_prior()
        self.calls.clear()

    def test_bad_manifest_put_cannot_disconnect_the_previous_generation(self):
        self.prepare_promotion()
        respond = self.respond

        def corrupt(method, path, body, headers):
            if (method, path) == ("PUT", self.remote / "manifest.json"):
                body = b"{}"
            return respond(method, path, body, headers)

        with patch.object(self, "respond", corrupt), self.assertRaisesRegex(ValueError, "content"):
            publisher.publish(self.settings)
        self.assertNotIn(("PUT", self.latest), self.calls)
        self.assertEqual(self.latest.read_bytes(), self.previous)
        self.assert_prior()

    def test_interrupted_put_preserves_previous_remote_pointer(self):
        self.prepare_promotion()
        self.interrupt_pointer()
        self.assertEqual(self.latest.read_bytes(), self.previous)

    def test_retry_cannot_accept_or_rewrite_an_unproven_pointer(self):
        self.prepare_promotion()
        self.interrupt_pointer()
        # Include the historical failure after DELETE, before the replacement PUT.
        intended = (self.state / "marts/lake-bbbbbbbb/latest.json").read_bytes()
        for value in (
            None,
            self.previous,
            b"{",
            intended.replace(b"lake-bbbbbbbb", b"lake-cccccccc"),
            intended.replace(b"manifest_sha256", b"other"),
            intended.replace(json.loads(intended)["manifest_sha256"].encode(), b"0" * 64),
            intended.replace(b"{", b'{"run_id":"lake-cccccccc",'),
        ):
            with self.subTest(value=value):
                if value is None:
                    self.latest.unlink(missing_ok=True)
                else:
                    self.latest.write_bytes(value)
                with self.assertRaises((ValueError, s3client.StoreError)):
                    publisher.publish(self.settings)
                self.assert_held()
                self.assertEqual(self.latest.read_bytes() if self.latest.exists() else None, value)
                self.assertFalse((self.state / "mirror/lake-bbbbbbbb").exists())

    def interrupt_mirror(self):
        with patch.object(publisher.objectstore, "download", side_effect=OSError("stop")):
            with self.assertRaisesRegex(OSError, "stop"):
                publisher.publish(self.settings)
        self.assert_prior()
        self.calls.clear()

    def test_retry_race_during_deep_or_mirror_get_cannot_advance_local_state(self):
        self.prepare_promotion()
        self.interrupt_mirror()
        intended = self.latest.read_bytes()
        newer = intended.replace(b"lake-bbbbbbbb", b"lake-cccccccc")
        target = ("GET", self.remote / snapshot.PRODUCER_RECEIPT)
        for read in (1, 2):
            self.calls.clear()
            self.latest.write_bytes(intended)

            def race(method, path, read=read):
                if (method, path) == target and self.calls.count(target) == read:
                    self.latest.write_bytes(newer)

            self.on_request = race
            with self.subTest(read=read), self.assertRaisesRegex(ValueError, "latest.json"):
                publisher.publish(self.settings)
            self.assert_held()
            self.assertEqual(self.calls.count(target), read)
            self.assertEqual(self.latest.read_bytes(), newer)

    def test_fresh_publish_reads_each_body_before_and_after_commit(self):
        self.prepare_promotion()
        self.assertEqual(publisher.publish(self.settings)["state"], "published")
        marker = self.calls.index(("PUT", self.remote / "manifest.json"))
        switch = self.calls.index(("PUT", self.latest))
        self.assertLess(marker, switch)
        self.assertNotIn(("DELETE", self.latest), self.calls)
        for body in [*self.remote.glob("*.parquet"), self.remote / snapshot.PRODUCER_RECEIPT]:
            first, second = [i for i, op in enumerate(self.calls) if op == ("GET", body)]
            self.assertLess(first, marker)
            self.assertLess(switch, second)

    def test_retry_rechecks_all_ten_bodies_twice_without_upload(self):
        self.prepare_promotion()
        self.interrupt_mirror()
        self.assertEqual(publisher.publish(self.settings)["state"], "published")
        bodies = sorted(self.remote.glob("*.parquet")) + [self.remote / snapshot.PRODUCER_RECEIPT]
        self.assertEqual(len(bodies), 10)
        reads = [p for method, p in self.calls if method == "GET" and p in bodies]
        self.assertEqual(reads, bodies * 2)
        self.assertFalse(any(method in ("PUT", "DELETE") for method, _ in self.calls))
        self.assertIn("lake-bbbbbbbb", json.loads(self.registry.read_bytes()))
        self.calls.clear()
        self.assertEqual(publisher.publish(self.settings)["state"], "unchanged")
        self.assertEqual(self.calls, [])

    def test_both_gets_detect_changed_bytes_despite_matching_metadata(self):
        self.prepare_promotion()
        self.interrupt_mirror()
        target = ("GET", self.remote / snapshot.PRODUCER_RECEIPT)
        respond = self.respond
        for read, error in ((1, "sha256 mismatch"), (2, "downloaded bytes")):
            self.calls.clear()

            def corrupt(method, path, *args, read=read):
                status, metadata, body = respond(method, path, *args)
                metadata["X-Amz-Version-Id"] = "null" if read == 1 else "same"
                if (method, path) == target and self.calls.count(target) == read:
                    body = b"!" + body[1:]
                return status, metadata, body

            with self.subTest(read=read), patch.object(self, "respond", corrupt):
                with self.assertRaisesRegex(ValueError, error):
                    publisher.publish(self.settings)
                self.assert_held()
                self.assertFalse((self.state / "mirror/lake-bbbbbbbb").exists())

    def test_no_pointer_put_without_the_predecessor_and_its_validator(self):
        latest = self.store / "latest.json"
        for current, tag in ((None, ""), (b"newer", None), (b"prior", ""), (b"prior", '"null"')):
            with self.subTest(current=current, tag=tag):
                if current is not None:
                    latest.write_bytes(current)
                self.calls.clear()
                validator = self.etag(latest) if tag is None else tag
                with patch.object(self, "etag", return_value=validator):
                    with self.assertRaises((ValueError, s3client.StoreError)):
                        self.client.put_if_current("bucket", "marts/latest.json", b"next", b"prior")
                self.assertEqual(self.calls, [("GET", latest)])

    def assert_competing_put_wins(self):
        latest = self.store / "latest.json"

        def race(method, path):
            if (method, path) == ("PUT", latest):
                latest.write_bytes(b"winner")

        self.on_request = race
        with self.assertRaises(s3client.StoreError) as error:
            publisher.publish(self.settings)
        self.assertEqual(error.exception.status, 412)
        self.assertEqual(latest.read_bytes(), b"winner")
        self.assertEqual(self.calls.count(("PUT", latest)), 1)

    def test_initial_pointer_creation_cannot_overwrite_a_racing_writer(self):
        self.assert_competing_put_wins()
        self.assertFalse((self.state / "publish-state.json").exists())

    def test_concurrent_pointer_put_cannot_replace_a_winner(self):
        self.prepare_promotion()
        self.assert_competing_put_wins()
        self.assert_prior()
        self.assertEqual(self.registry.read_bytes(), self.managed)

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

    def test_retained_receipt_tamper_or_loss_refuses_pointer_reuse(self):
        self.first_publish()
        path = self.state / "marts/lake-aaaaaaaa" / snapshot.PRODUCER_RECEIPT
        original = path.read_bytes()
        for replacement in (None, original + b" "):
            with self.subTest(replacement=replacement):
                if replacement is None:
                    path.unlink()
                else:
                    path.write_bytes(replacement)
                with self.assertRaisesRegex(ValueError, "producer receipt"):
                    publisher.publish(self.settings)
                self.assert_prior()
                path.write_bytes(original)

    def test_receipt_download_failure_preserves_pointer_and_retry_recovers(self):
        self.first_publish()
        self.next_receipt()
        download = publisher.objectstore.download

        def tamper(target, base, generation, manifest):
            download(target, base, generation, manifest)
            (target / snapshot.PRODUCER_RECEIPT).write_bytes(b"wrong receipt")

        with patch.object(publisher.objectstore, "download", tamper):
            with self.assertRaisesRegex(ValueError, "producer receipt digest"):
                publisher.publish(self.settings)
        self.assert_prior()
        self.assertFalse((self.state / "mirror/lake-bbbbbbbb").exists())
        self.assertFalse(list((self.state / "mirror").glob(".mirror-stage-*")))
        self.assertEqual(publisher.publish(self.settings)["state"], "published")
        expected = self.receipt_path.read_bytes()
        for directory in ("marts", "mirror"):
            self.assertEqual(
                (self.state / directory / "lake-bbbbbbbb" / snapshot.PRODUCER_RECEIPT).read_bytes(),
                expected,
            )

    def test_pointer_failure_retains_receipt_and_retry_reuses_generation(self):
        self.first_publish()
        self.next_receipt()
        atomic_json = publisher.atomic_json

        def fail_pointer(path, value):
            if path == self.state / "publish-state.json":
                raise OSError("injected pointer failure")
            return atomic_json(path, value)

        with patch.object(publisher, "atomic_json", fail_pointer):
            with self.assertRaisesRegex(OSError, "injected pointer"):
                publisher.publish(self.settings)
        self.assert_prior()
        directory = self.state / "marts/lake-bbbbbbbb"
        before = {p.name: p.read_bytes() for p in directory.iterdir()}
        incomplete = json.loads(before["manifest.json"])
        del incomplete["producer_receipt"]
        (directory / "manifest.json").write_text(json.dumps(incomplete))
        (directory / snapshot.PRODUCER_RECEIPT).unlink()
        with self.assertRaisesRegex(ValueError, "missing its original producer receipt"):
            publisher.publish(self.settings)
        self.assert_prior()
        for name, payload in before.items():
            (directory / name).write_bytes(payload)
        self.assertEqual(publisher.publish(self.settings)["state"], "published")
        self.assertEqual({p.name: p.read_bytes() for p in directory.iterdir()}, before)
        self.assertEqual(
            (directory / snapshot.PRODUCER_RECEIPT).read_bytes(), self.receipt_path.read_bytes()
        )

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
    def test_receipt_transfer_verifies_exact_bytes_and_cleans_remote_pair(self):
        source = snapshot.CHECKPOINT_PARENT / "token-marts-checkpoint-owned" / "source.duckdb"
        database, receipt = b"database fixture", b' { "accepted": true }\n'
        proof = {
            "path": str(source),
            "bytes": len(database),
            "sha256": hashlib.sha256(database).hexdigest(),
            "receipt_bytes": len(receipt),
            "receipt_sha256": hashlib.sha256(receipt).hexdigest(),
        }
        settings = {"host": "fixture", "lake": "/lake", "receipt": "/receipt"}
        for corrupt in (False, True):
            commands = []

            def remote(host, command, *, commands=commands, corrupt=corrupt, **kwargs):
                commands.append(command)
                if "input" in kwargs:
                    return SimpleNamespace(returncode=0, stdout=json.dumps(proof))
                if command.startswith("sudo -n cat "):
                    payload = receipt if command.endswith(snapshot.PRODUCER_RECEIPT) else database
                    kwargs["stdout"].write(
                        payload + (b"!" if corrupt and payload == receipt else b"")
                    )

            with self.subTest(corrupt=corrupt), tempfile.TemporaryDirectory() as temporary:
                stage = Path(temporary)
                with patch.object(publisher, "remote", remote):
                    if corrupt:
                        with self.assertRaisesRegex(ValueError, "transfer digest"):
                            publisher.acquire(settings, stage)
                    else:
                        publisher.acquire(settings, stage)
                        self.assertEqual((stage / snapshot.PRODUCER_RECEIPT).read_bytes(), receipt)
                self.assertIn(str(source), commands[-2])
                self.assertIn(str(source.parent / snapshot.PRODUCER_RECEIPT), commands[-2])
                self.assertTrue(commands[-1].startswith("sudo -n rmdir -- "))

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
