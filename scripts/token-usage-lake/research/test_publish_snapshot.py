"""publish_snapshot: exact snapshot proof, atomic immutable generations, accepted Rill untouched.

Runs against the fake S3 of test_marts_s3 and a synthetic lake; nothing here reaches ssh,
Docker or the network.
"""

import json
import os
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

import duckdb
import objectstore
import publish_snapshot as ps
from test_marts_s3 import FakeS3

ROWS = {"calls": 5, "requests": 3, "tasks": 2, "tool_invocations": 7}


def make_lake(path, rows=ROWS):
    connection = duckdb.connect(str(path))
    for table, count in rows.items():
        connection.execute(
            f"CREATE TABLE {table}(id INTEGER, model VARCHAR, account VARCHAR, "
            "effort VARCHAR, points DOUBLE)"
        )
        connection.executemany(
            f"INSERT INTO {table} VALUES (?, 'm', 'a', 'high', 1.5)",
            [(i,) for i in range(count)],
        )
    for table in ("meter_hourly", "points_hourly", "tool_use", "limit_state"):
        connection.execute(f"CREATE TABLE {table}(account VARCHAR, points DOUBLE)")
        connection.execute(f"INSERT INTO {table} VALUES ('a', 1.0)")
    connection.close()


def make_receipt(path, run="8dad1791-46d2-4344-93fc-9c6bfba1b335", counts=ROWS, **overrides):
    receipt = {
        "run_id": run,
        "accepted": True,
        "data_quality": {"quality_status": "passed"},
        "fact_counts": dict(counts),
        "observed_through_epoch": time.time() - 9 * 86400,
        "completed_epoch": time.time() - 90,
    }
    receipt.update(overrides)
    Path(path).write_text(json.dumps(receipt))
    return receipt


class PublishSnapshotTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.state = self.tmp / "state"
        self.lake, self.receipt = self.tmp / "lake.duckdb", self.tmp / "receipt.json"
        make_lake(self.lake)
        make_receipt(self.receipt)
        self.fake = FakeS3().__enter__()
        self._env = dict(os.environ)
        os.environ.update(
            S3_ENDPOINT=f"http://{self.fake.endpoint}",
            S3_ACCESS_KEY_ID="test-key",
            S3_SECRET_ACCESS_KEY=uuid.uuid4().hex,
        )

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        self.fake.__exit__(None, None, None)
        self._tmp.cleanup()

    def run_main(self, *extra):
        return ps.main(
            [
                "--receipt-file",
                str(self.receipt),
                "--lake-file",
                str(self.lake),
                "--state",
                str(self.state),
                "--base",
                "fake/bucket/marts",
                *extra,
            ]
        )

    def test_publishes_one_verified_generation_and_reports_freshness_separately(self):
        with mock.patch.object(
            subprocess,
            "run",
            side_effect=AssertionError("no subprocess: Docker/Rill must stay untouched"),
        ):
            self.assertEqual(self.run_main(), 0)
        generation = "lake-8dad1791"
        self.assertTrue((self.state / "marts" / generation / "manifest.json").is_file())
        self.assertTrue((self.state / "mirror" / generation / "manifest.json").is_file())
        self.assertEqual(os.readlink(self.state / "mirror" / "current"), generation)
        (publication,) = (self.state / "publish-receipts").glob(f"{generation}-*.json")
        data = json.loads(publication.read_text())
        self.assertEqual(data["schema"], ps.SCHEMA)
        self.assertEqual(data["lake"]["fact_counts"], ROWS)
        self.assertGreater(data["freshness"]["source_event_age_s"], 8 * 86400)
        self.assertLess(data["freshness"]["collection_age_s"], 3600)
        self.assertEqual(data["rill"], {"touched": False, "docker_used": False})
        self.assertTrue(data["mirror_members_verified"])
        self.assertIn("manifest.json", data["members"])
        self.assertEqual(
            json.loads((self.state / "publish-state.json").read_text())["generation"], generation
        )
        self.assertEqual(
            list((self.state / "marts").glob(".stage-*"))
            + list((self.state / "mirror").glob(".stage-*")),
            [],
        )

    def test_second_run_for_the_same_lake_run_does_nothing(self):
        self.assertEqual(self.run_main(), 0)
        before = sorted(p.name for p in (self.state / "publish-receipts").iterdir())
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(
            before, sorted(p.name for p in (self.state / "publish-receipts").iterdir())
        )

    def test_a_copy_that_is_not_the_receipted_snapshot_is_refused_exactly(self):
        # 90 % would have passed the old check: one extra receipted call (5 of 6) is refused here.
        make_receipt(self.receipt, counts={**ROWS, "calls": ROWS["calls"] + 1})
        self.assertEqual(self.run_main(), 1)
        self.assertFalse((self.state / "marts" / "lake-8dad1791").exists())
        self.assertFalse((self.state / "publish-state.json").exists())

    def test_unaccepted_or_failed_quality_receipt_is_refused(self):
        for change in (
            {"accepted": False},
            {"data_quality": {"quality_status": "failed"}},
            {"fact_counts": {}},
        ):
            make_receipt(self.receipt, **change)
            with self.subTest(change=change):
                self.assertEqual(self.run_main(), 1)
        self.assertFalse((self.state / "marts").exists() and any((self.state / "marts").iterdir()))

    def test_a_run_that_completes_during_the_copy_is_refused(self):
        transport = ps.FileTransport(self.receipt, self.lake)
        original = transport.copy_lake

        def copy_then_new_run(destination):
            sha = original(destination)
            make_receipt(self.receipt, run="ffffffff-0000-0000-0000-000000000000")
            return sha

        transport.copy_lake = copy_then_new_run
        with self.assertRaisesRegex(ps.Refused, "another run during the copy"):
            ps.prove_snapshot(transport, self.tmp / "copy.duckdb")

    def test_transfer_hash_mismatch_is_refused(self):
        transport = ps.FileTransport(self.receipt, self.lake)
        transport.copy_lake = lambda destination: (Path(destination).write_bytes(b"x"), "0" * 64)[1]
        with self.assertRaisesRegex(ps.Refused, "hash mismatch"):
            ps.prove_snapshot(transport, self.tmp / "copy.duckdb")

    def test_existing_generation_with_other_content_is_never_deleted_or_overwritten(self):
        final = self.state / "marts" / "lake-8dad1791"
        final.mkdir(parents=True)
        (final / "manifest.json").write_text('{"version":1,"tables":{},"created_epoch":1}')
        (final / "keep.txt").write_text("evidence")
        self.assertEqual(self.run_main(), 1)
        self.assertEqual((final / "keep.txt").read_text(), "evidence")

    def test_tampered_member_is_refused_before_anything_is_published(self):
        original = ps.marts.build

        def tamper(*args, **kwargs):
            manifest = original(*args, **kwargs)
            first = next(Path(args[1]).glob("*.parquet"))
            first.write_bytes(first.read_bytes() + b"x")
            return manifest

        with mock.patch.object(ps.marts, "build", tamper):
            self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.fake.objects, {})
        self.assertFalse((self.state / "marts" / "lake-8dad1791").exists())
        self.assertEqual(list((self.state / "marts").glob(".stage-*")), [])

    def test_lock_held_by_another_publisher_is_not_waited_for(self):
        import fcntl

        self.state.mkdir(parents=True)
        with (self.state / "publish-live.lock").open("a") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            self.assertEqual(self.run_main(), ps.EX_TEMPFAIL)

    def test_dry_run_proves_the_snapshot_and_publishes_nothing(self):
        self.assertEqual(self.run_main("--dry-run"), 0)
        self.assertEqual(self.fake.objects, {})
        self.assertFalse((self.state / "publish-state.json").exists())

    def test_publication_receipt_carries_no_credential_or_payload(self):
        self.assertEqual(self.run_main(), 0)
        (publication,) = (self.state / "publish-receipts").glob("*.json")
        text = publication.read_text()
        self.assertNotIn("test-key", text)
        self.assertNotIn(os.environ["S3_SECRET_ACCESS_KEY"], text)
        self.assertNotIn("/home/", text)
        self.assertIs(objectstore.POINTER in json.loads(text)["members"], False)


if __name__ == "__main__":
    unittest.main()
