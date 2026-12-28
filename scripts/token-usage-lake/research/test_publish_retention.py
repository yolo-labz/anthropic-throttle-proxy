"""Local-only controls for expiry; no production paths, SSH or object writes."""

import json
import os
import tempfile
import unittest
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import publish_retention as retention


class RetentionTests(unittest.TestCase):
    def setUp(self):
        # CI runners use umask 0002; the publisher refuses files that a group can write.
        self.addCleanup(os.umask, os.umask(0o022))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = datetime(2026, 12, 26, 2, tzinfo=retention.BRT).timestamp()
        self.registry = self.root / "publish-retention-managed.json"
        self.pins = self.root / "publish-retention-pins.json"
        self.pointer = self.root / "publish-state.json"
        self.pins.write_text("[]")
        for root in ("warehouse-modeler", "marts", "mirror"):
            (self.root / root).mkdir()
        self.managed = {}
        self.expired, self.caches = self.bundle(1, self.now - 9 * 86400)
        self.pinned, self.pinned_caches = self.bundle(2, self.now - 8 * 86400)
        self.daily, self.daily_caches = self.bundle(3, self.now - 4 * 86400)
        for i in range(4, 16):
            self.latest, _ = self.bundle(i, self.now - (16 - i) * 3600)
        self.registry.write_text(json.dumps(self.managed))
        self.pins.write_text(json.dumps([self.pinned]))
        self.point_at(self.latest)

    def point_at(self, name):
        self.pointer.write_text(json.dumps({"generation": name, "published_epoch": self.now}))
        self.result = {"state": "unchanged", "generation": name}

    def bundle(self, number, epoch):
        name = f"lake-{number:08x}"
        source = self.root / "warehouse-modeler" / f"lake-{name}.duckdb"
        source.write_bytes(b"warehouse")
        attrs = source.stat()
        raw = b'{"tables":{"fact_calls":{}}}'
        self.managed[name] = {
            "epoch": epoch,
            "source": [attrs.st_dev, attrs.st_ino, attrs.st_size],
            "manifest_sha256": sha256(raw).hexdigest(),
        }
        marts, mirror = (self.root / folder / name for folder in ("marts", "mirror"))
        for dest in (marts, mirror):
            dest.mkdir()
            # objectstore.download writes a formatted JSON document, not the mart's bytes.
            manifest = (
                raw if dest == marts else (json.dumps(json.loads(raw), indent=2) + "\n").encode()
            )
            (dest / "manifest.json").write_bytes(manifest)
            (dest / "producer-receipt.json").write_bytes(b"receipt")
            (dest / "fact_calls.parquet").write_bytes(b"fact")
        canonical = json.dumps(json.loads(raw), sort_keys=True, separators=(",", ":")).encode()
        (marts / "latest.json").write_text(
            json.dumps(
                {
                    "run_id": name,
                    "manifest_sha256": sha256(canonical).hexdigest(),
                }
            )
        )
        return name, (source, marts, mirror)

    def prune(self):
        return retention.prune(self.root, self.result, self.now)

    def test_an_open_cache_is_kept_until_it_is_closed(self):
        # CI has no lsof. The real one prints a line per open file, or nothing with exit code 1.
        checker = self.root / "lsof"
        for answer, key, expected in (
            ("echo p1", "skipped", {self.expired: "cache is open"}),
            ("echo failed >&2; exit 1", "skipped", {self.expired: "open-file check failed"}),
            ("exit 1", "removed", [self.expired]),
        ):
            checker.write_text(f"#!/bin/sh\n{answer}\n")
            checker.chmod(0o755)
            with patch.object(retention.shutil, "which", return_value=str(checker)):
                self.assertEqual(self.prune()[key], expected)

    def test_a_missing_open_file_checker_keeps_every_cache(self):
        with patch.object(retention.shutil, "which", return_value=None):
            self.assertIn("unavailable", self.prune()["skipped"][self.expired])
        self.assertTrue(all(p.exists() for p in self.caches))

    def test_prune_bundle_preserve_pins_daily_and_legacy(self):
        legacy, legacy_paths = self.bundle(33, self.now - 50 * 86400)
        self.assertNotIn(legacy, json.loads(self.registry.read_text()))
        with patch.object(retention, "_open_members", return_value=False):
            self.assertEqual(self.prune()["removed"], [self.expired])
        self.assertFalse(any(p.exists() for p in self.caches))
        for paths in (self.pinned_caches, self.daily_caches, legacy_paths):
            self.assertTrue(all(p.exists() for p in paths))
        self.assertEqual(json.loads(self.pointer.read_text())["generation"], self.latest)
        self.assertNotIn(self.expired, json.loads(self.registry.read_text()))

    def test_old_current_and_malformed_pins_are_protected(self):
        self.point_at(self.expired)
        self.assertEqual(self.prune()["removed"], [])
        self.point_at(self.latest)
        self.pins.write_text('["../../outside"]')
        with self.assertRaisesRegex(ValueError, "retention pins"):
            self.prune()
        self.assertTrue(all(p.exists() for p in self.caches))

    def test_changed_manifest_or_symlink_refuses_retirement(self):
        source, marts, _ = self.caches
        (marts / "manifest.json").write_text("{}")
        self.assertIn("manifest changed", self.prune()["skipped"][self.expired])
        source.rename(source.with_name("original.duckdb"))
        source.symlink_to("original.duckdb")
        self.assertIn("owner-controlled", self.prune()["skipped"][self.expired])
        self.assertTrue(all(p.exists() for p in self.caches))

    def test_changes_in_mirror_manifest_are_not_cosmetic(self):
        _, _, mirror = self.caches
        (mirror / "manifest.json").write_text('{"tables":{"fact_calls":{"unexpected":true}}}')
        self.assertIn("mirror manifest changed", self.prune()["skipped"][self.expired])
        self.assertTrue(all(p.exists() for p in self.caches))

    def test_wrong_local_upload_pointer_protects_generation(self):
        _, marts, _ = self.caches
        (marts / "latest.json").write_text('{"run_id":"lake-00000002"}')
        self.assertIn("mart upload pointer changed", self.prune()["skipped"][self.expired])
        self.assertTrue(all(p.exists() for p in self.caches))

    def test_resume_interrupted_retirement_checks_pins_and_open_members(self):
        def interrupt(path):
            (path / "manifest.json").unlink()
            raise OSError("stopped during removal")

        with patch.object(retention, "_open_members", return_value=False):
            with patch.object(retention.shutil, "rmtree", side_effect=interrupt):
                self.assertIn("stopped", self.prune()["skipped"][self.expired])
        hidden = [path.with_name(".retiring-" + path.name) for path in self.caches]
        self.pins.write_text(json.dumps([self.pinned, self.expired]))
        self.assertEqual(self.prune()["removed"], [])
        self.pins.write_text(json.dumps([self.pinned]))
        with patch.object(retention, "_open_members", return_value=True):
            self.assertEqual(self.prune()["skipped"][self.expired], "cache is open")
        self.assertTrue(all(path.exists() for path in hidden))
        with patch.object(retention, "_open_members", return_value=False):
            unexpected = hidden[1] / "unrelated"
            unexpected.touch()
            self.assertIn(self.expired, self.prune()["skipped"])
            self.assertTrue(unexpected.exists())
            unexpected.unlink()
            self.assertEqual(self.prune()["removed"], [self.expired])
        self.assertFalse(any(path.exists() for path in hidden))
        self.assertNotIn(self.expired, json.loads(self.registry.read_text()))

    def test_failed_second_rename_restores_all_paths(self):
        rename = Path.rename

        def fail_one(path, destination):
            if path == self.caches[2]:
                raise OSError("injected rename refusal")
            return rename(path, destination)

        with patch.object(retention, "_open_members", return_value=False):
            with patch.object(Path, "rename", fail_one):
                self.assertIn("rename refusal", self.prune()["skipped"][self.expired])
        self.assertTrue(all(p.exists() for p in self.caches))
        self.assertFalse(list(self.root.glob("*/.retiring-*")))

    def test_daily_window_uses_brt_with_seven_calendar_days(self):
        epochs = {f"recent{i}": self.now - i * 60 for i in range(12)}
        epochs["six-days"] = self.now - 6 * 86400
        epochs["seven-days"] = self.now - 7 * 86400
        keep = retention._kept(epochs, self.now)
        self.assertEqual(len(keep), 13)
        self.assertIn("six-days", keep)
        self.assertNotIn("seven-days", keep)
