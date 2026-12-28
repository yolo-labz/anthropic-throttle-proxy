"""Run: python -m unittest discover -s scripts/token-usage-lake/research -v."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import duckdb
import science
import snapshots


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.lake = self.root / "lake"
        self.out = self.root / "snapshots"
        (self.lake / "runtime").mkdir(parents=True)
        self.db = self.lake / "lake.duckdb"
        with duckdb.connect(str(self.db)) as con:
            con.execute(
                "CREATE TABLE calls(at_brt TIMESTAMP, provider VARCHAR, model VARCHAR, "
                "effort_used VARCHAR, input BIGINT, output BIGINT, "
                "cache_read BIGINT, cache_write BIGINT)"
            )
            con.execute(
                "INSERT INTO calls VALUES ('2026-11-13 20:00:00','p','m','high',NULL,4,0,0)"
            )
            con.execute(
                "CREATE TABLE requests AS SELECT at_brt, 'a' AS account, model, "
                "200 AS status, input, output, 0.1 AS list_usd FROM calls"
            )
            con.execute(
                "CREATE TABLE tool_invocations AS SELECT at_brt, 'direct' AS source, "
                "'read' AS tool, 'requested' AS status, NULL::BOOLEAN AS error, "
                "NULL::DOUBLE AS duration_ms FROM calls"
            )
            con.execute("CREATE TABLE tasks(x INTEGER)")
            con.execute(
                "CREATE TABLE lake_watermark AS SELECT TIMESTAMP '2026-11-13 20:00:30' "
                "AS observed_through_brt"
            )
        self.receipt("a1")

    def receipt(self, run):
        value = {
            "run_id": run,
            "input_fingerprint": "fixture",
            "completed_epoch": time.time(),
            "observed_through_epoch": 1794610830,
            "fact_counts": {"calls": 1, "requests": 1, "tasks": 0, "tool_invocations": 1},
        }
        # Use the actual fixture timestamp, independent of the test runner's timezone.
        with duckdb.connect(str(self.db), read_only=True) as con:
            value["observed_through_epoch"] = con.execute(
                "SELECT epoch(observed_through_brt) + 10800 FROM lake_watermark"
            ).fetchone()[0]
            value["fact_counts"]["calls"] = con.execute("SELECT count(*) FROM calls").fetchone()[0]
        self.receipt_path = self.lake / "runtime/latest-complete.json"
        self.receipt_path.write_text(json.dumps(value))

    def test_missing_measures_and_partial_bins_are_not_zero(self):
        snapshots.publish(self.lake, self.out)
        with duckdb.connect() as con:
            row = (
                con.read_parquet(str(self.out / "a1/calls_60s/**/*.parquet"))
                .project("events,input_observed,input_tokens,bucket_closed_by_watermark")
                .fetchall()[0]
            )
        self.assertEqual(row, (1, 0, None, False))

    def test_late_arrival_rebuild_keeps_previous_snapshot(self):
        first = snapshots.publish(self.lake, self.out)
        with duckdb.connect(str(self.db)) as con:
            con.execute(
                "INSERT INTO calls SELECT at_brt - INTERVAL 1 DAY,provider,model,effort_used,"
                "input,output,cache_read,cache_write FROM calls"
            )
        self.receipt("b2")
        second = snapshots.publish(self.lake, self.out)
        self.assertEqual(second["counts"]["calls"], 2)
        self.assertEqual(json.loads((self.out / "a1/manifest.json").read_text()), first)
        # The unchanged day is shared by hard link; historical rows are not copied per generation.
        unchanged = next((self.out / "a1/calls").rglob("*.parquet"))
        relative = unchanged.relative_to(self.out / "a1")
        self.assertEqual(unchanged.stat().st_ino, (self.out / "b2" / relative).stat().st_ino)

    def test_active_writer_defers_without_publishing(self):
        self.db.with_suffix(".duckdb.wal").write_text("active")
        with self.assertRaisesRegex(RuntimeError, "writer active"):
            snapshots.publish(self.lake, self.out)
        self.assertFalse((self.out / "latest.json").exists())

    def test_changed_receipt_during_copy_is_rejected(self):
        original = snapshots.shutil.copyfile

        def changing_copy(src, dst):
            result = original(src, dst)
            self.receipt("b2")
            return result

        with patch.object(snapshots.shutil, "copyfile", changing_copy):
            with self.assertRaisesRegex(RuntimeError, "source changed"):
                snapshots.publish(self.lake, self.out)
        self.assertFalse((self.out / "latest.json").exists())

    def test_new_materialization_cannot_publish_under_previous_receipt(self):
        with duckdb.connect(str(self.db)) as con:
            con.execute("UPDATE calls SET output=99")
        with self.assertRaisesRegex(RuntimeError, "writer active"):
            snapshots.publish(self.lake, self.out)
        self.assertFalse((self.out / "latest.json").exists())

    def test_pointer_recovers_after_publish_crash(self):
        snapshots.publish(self.lake, self.out)
        (self.out / "latest.json").unlink()
        snapshots.publish(self.lake, self.out)
        self.assertEqual(json.loads((self.out / "latest.json").read_text())["run_id"], "a1")

    def test_pinned_snapshot_survives_latest_pointer_advancing(self):
        first = snapshots.publish(self.lake, self.out)
        with duckdb.connect(str(self.db)) as con:
            con.execute("UPDATE calls SET output=99")
        self.receipt("b2")
        snapshots.publish(self.lake, self.out)
        with patch.dict("os.environ", {"SCIENCE_SNAPSHOT_RUN_ID": "a1"}):
            path, pinned = science.latest_snapshot(self.out)
        self.assertEqual(pinned, first)
        with duckdb.connect() as con:
            output = con.read_parquet(str(path / "calls/**/*.parquet")).project("output").fetchall()
        self.assertEqual(output, [(4,)])


class RetentionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "snapshots"
        self.objects = self.out / ".objects"
        self.objects.mkdir(parents=True)
        self.pins = self.out / "protected.txt"
        self.pins.write_text("f1\n")
        self.now = 10000 * 86400 + 1800
        # Retry a promoted run older than the newest 200 on disk.
        latest = self.generation("a1", 60 * 86400, "a")
        snapshots.atomic_json(self.out / "latest.json", latest)
        (self.root / "runtime").mkdir()
        snapshots.atomic_json(
            self.root / "runtime/latest-complete.json",
            {
                "run_id": "a1",
                "completed_epoch": latest["completed_epoch"],
                "observed_through_epoch": 1,
                "input_fingerprint": "test",
                "fact_counts": {"calls": 1},
            },
        )

    def generation(self, run, age, *keys):
        directory = self.out / run
        directory.mkdir()
        files = {}
        for key in keys:
            obj = self.objects / (key * 64 + ".parquet")
            obj.touch()
            name = key + ".parquet"
            (directory / name).hardlink_to(obj)
            files[name] = {"sha256": key * 64, "bytes": 0}
        manifest = {
            "version": 1,
            "run_id": run,
            "completed_epoch": self.now - age,
            "observed_through_epoch": 1,
            "source_fingerprint": "test",
            "data_quality": {"source_freshness_1200": "not_recorded"},
            "counts": {"calls": 1},
            "files": files,
        }
        (directory / "manifest.json").write_text(json.dumps(manifest))
        return manifest

    def retry(self):
        with patch.object(snapshots.time, "time", return_value=self.now):
            result = snapshots.publish(self.root, self.out)
        self.assertEqual(result, json.loads((self.out / "latest.json").read_bytes()))

    def test_publish_reclaims_only_expired_runs_and_their_unreferenced_objects(self):
        recent = {f"e{i:03x}" for i in range(200)}
        for age, run in enumerate(sorted(recent)):
            self.generation(run, age, "b")
        self.generation("c0", 200, "c", "b", "d", "e")
        self.generation("f1", 50 * 86400, "d")
        # The manifest protects the object even when its generation link is missing.
        (self.out / "f1/d.parquet").unlink()
        (self.root / "other").hardlink_to(self.out / "c0/e.parquet")
        self.generation("c1", 3600, "1")
        self.generation("c2", 3601, "2")
        self.generation("c3", 48 * 3600, "3")
        self.generation("c4", 30 * 86400, "4")
        self.generation("c5", 30 * 86400 + 1, "5")
        self.generation("c6", 50 * 86400, "6")
        self.retry()
        kept = {d.name for d in self.out.iterdir() if d.is_dir()}
        self.assertEqual(kept, recent | {".objects", "a1", "f1", "c1", "c3", "c4"})
        self.assertEqual(
            {p.name for p in self.objects.iterdir()}, {k * 64 + ".parquet" for k in "abde134"}
        )
        self.retry()
        self.assertEqual(kept, {d.name for d in self.out.iterdir() if d.is_dir()})

    @patch.object(snapshots, "NEWEST_SNAPSHOTS", 0)
    def test_missing_empty_malformed_or_symlinked_list_prevents_all_removal(self):
        self.generation("e0c8", 50 * 86400, "c")
        self.pins.unlink()
        for content in (None, b"", b"f1\n../bad\n", b"\xff", b"symlink"):
            with self.subTest(content=content):
                if content == b"symlink":
                    target = self.root / "external"
                    target.write_text("f1\n")
                    self.pins.unlink()
                    self.pins.symlink_to(target)
                elif content is not None:
                    self.pins.write_bytes(content)
                self.retry()
                self.assertTrue((self.out / "e0c8/c.parquet").exists())
                self.assertTrue((self.objects / ("c" * 64 + ".parquet")).exists())

    @patch.object(snapshots, "NEWEST_SNAPSHOTS", 0)
    def test_retry_after_interruption_removes_hidden_run_and_unreferenced_objects(self):
        self.generation("c1", 50 * 86400, "b", "a")

        def interrupt(path):
            (path / "manifest.json").unlink()
            raise OSError("stopped during removal")

        with patch.object(snapshots.shutil, "rmtree", side_effect=interrupt):
            self.retry()
        retired = self.out / ".expired-c1"
        self.assertTrue((retired / "b.parquet").exists())
        self.pins.unlink()
        self.retry()
        self.assertTrue(retired.exists())
        self.pins.write_text("f1\n")
        self.generation("c2", 51 * 86400, "c")
        self.retry()
        self.assertFalse(retired.exists())
        self.assertFalse((self.out / "c2").exists())
        self.assertEqual(list(self.objects.iterdir()), [self.objects / ("a" * 64 + ".parquet")])

    def test_abandoned_working_copy_is_removed_even_before_a_deferred_publish(self):
        stage = self.out / ".snapshot-leftover"
        stage.mkdir()
        (stage / "source.duckdb").touch()
        outside = self.root / "other"
        outside.mkdir()
        (self.out / ".snapshot-symlink").symlink_to(outside, target_is_directory=True)
        with patch.object(snapshots, "_publish", side_effect=snapshots.SnapshotDeferred):
            with self.assertRaises(snapshots.SnapshotDeferred):
                snapshots.publish(self.root, self.out)
        self.assertFalse(stage.exists())
        self.assertTrue(outside.exists())
        self.assertTrue((self.out / ".snapshot-symlink").is_symlink())

    def test_repeated_poll_skips_inventory(self):
        with patch.object(snapshots, "_retain_snapshots") as scan:
            snapshots.publish(self.root, self.out, previous_run="a1")
        scan.assert_not_called()

    def test_time_boundaries_and_unknown_epochs(self):
        hour, day = 3600, 86400
        now = self.now + 12 * hour  # Keep 47h, 48h and 49h in the same UTC day.
        times = {
            "latest": now,
            "at48": now - 48 * hour,
            "after48": now - 49 * hour,
            "day2": now - 47 * hour,
            "at30": now - 30 * day,
            "after30": now - 31 * day,
            "first": now - 10 * day,
            "second": now - 10 * day,
            "missing": None,
            "text": "old",
            "bool": True,
            "nan": float("nan"),
        }
        with patch.object(snapshots, "NEWEST_SNAPSHOTS", 0):
            expired = snapshots._expired_runs(times, "latest", set(), now)
        self.assertEqual(expired, {"after48", "after30", "second"})

    @patch.object(snapshots, "NEWEST_SNAPSHOTS", 0)
    def test_invalid_inventory_or_changed_pointer_aborts_before_deletion(self):
        self.generation("c1", 50 * 86400, "b")
        manifest = self.generation("f1", 50 * 86400, "c")
        path = self.out / "f1/manifest.json"
        for bad in (
            "{",
            json.dumps({**manifest, "run_id": "d1"}),
            json.dumps({**manifest, "files": {"x": {"sha256": "../outside"}}}),
        ):
            path.write_text(bad)
            self.retry()
            self.assertTrue((self.out / "c1/b.parquet").exists())
        path.write_text(json.dumps(manifest))
        pointer = self.out / "latest.json"
        published = json.loads(pointer.read_bytes())
        pointer.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "latest pointer changed"):
            snapshots._retain_snapshots(self.out, published)
        self.assertTrue((self.out / "c1/b.parquet").exists())
        self.assertTrue((self.objects / ("b" * 64 + ".parquet")).exists())


if __name__ == "__main__":
    unittest.main()
