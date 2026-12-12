import json
import os
import sqlite3
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from jrmshare import capabilities, common, db, media, replacement, transfer
from jrmshare.server_range import byte_range


class CapabilityTests(unittest.TestCase):
    def setUp(self):
        self.flags = {"--input", "--output", "--working-directory", "--codec", "--cq",
                      "--restoration-model-name", "--sharpen"}
        self.cap = capabilities.profile("0.12.3", self.flags)

    def test_safe_cli_snapshot(self):
        params = capabilities.validated(self.cap, {"codec": "h264", "cq": 30})
        command = capabilities.command("/opt/jasna/jasna", "/work/id/scratch", "/work/id/input.mp4",
                                       "/work/id/result.mkv", self.cap, params, self.cap)
        self.assertEqual(command[:7], ["/opt/jasna/jasna", "--input", "/work/id/input.mp4", "--output",
                                       "/work/id/result.mkv", "--working-directory", "/work/id/scratch"])
        self.assertNotIn("--output-container", command)
        self.assertIn("basicvsrpp", command)

    def test_rejects_unknown_flags_types_and_tampered_snapshots(self):
        for value in ({"working-directory": "/tmp"}, {"sharpen": float("nan")}, {"cq": True},
                      {"cq": 52}, {"codec": "h264 --device cpu"}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                capabilities.validated(self.cap, value)
        with self.assertRaises(ValueError):
            capabilities.command("b", "w", "s", "o", dict(self.cap, version="invalid"), {}, self.cap)
        self.assertIsNone(capabilities.profile("0.99.0", self.flags))

    def test_parse_progress_ignores_free_text(self):
        self.assertIsNone(capabilities.progress("Token from an unexpected child message"))
        self.assertEqual(capabilities.progress("52%|████ | 52/100 [00:10<00:09, 4.0it/s]")["eta"], 12)

    def test_models_and_overrides(self):
        flags = self.flags | {flag for key, field in capabilities.PARAMETERS.items()
                              for flag in field.get("flags", ["--" + key])}
        raw = capabilities.profile(capabilities.VERSION, flags)
        model = capabilities.MODEL
        for name in ["basicvsrpp", *capabilities.LTX]:
            quotas = {"models": [name], "secondary_models": [], "upscale_models": ["span"]}
            profile = capabilities.restrict(raw, defaults={model: "basicvsrpp"}, quotas=quotas)
            self.assertEqual(profile["parameters"][model]["options"], [name])
            self.assertNotIn("ltx-auto-split", profile["parameters"])
            params = capabilities.validated(profile, {}, quotas)
            args = capabilities.command("jasna", "w", "s", "o", profile, params, raw)
            self.assertEqual(args[args.index("--restoration-model-name") + 1], name)
            with self.assertRaises(ValueError):
                capabilities.validated(profile, params, {"models": []})
            with self.assertRaises(ValueError):
                capabilities.validated(profile, {"upscale": "realplksr"})
        base = {model: "ltx", "ltx-overlap": 25, "ltx-seed": 0}
        self.assertEqual(capabilities.merge_params(raw, base, {model: "basicvsrpp"}), {model: "basicvsrpp"})
        self.assertIsNone(capabilities.restrict(raw, quotas={"models": []}))
        self.assertEqual(len(raw["parameters"][model]["options"]), 6)

    def test_model_constraints(self):
        flags = self.flags | {flag for key, field in capabilities.PARAMETERS.items()
                              for flag in field.get("flags", ["--" + key])}
        raw = capabilities.profile(capabilities.VERSION, flags)
        ltx = {"restoration-model-name": "ltx"}
        for invalid in ({"ltx-overlap": 17}, ltx | {"ltx-overlap": 18}, ltx | {"compile-basicvsrpp": False},
                        {"max-clip-size": 50, "temporal-overlap": 25}, {"fmp4": True},
                        {"segments": "30-10"}, {"segments": "0-10", "frame-generation": "2x"},
                        {"encoder-settings": "command=foo"}, {"upscale-strength": 1}, {"ltx-seed": -1}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                capabilities.validated(raw, invalid)
        with self.assertRaises(ValueError):
            capabilities.validated(raw, ltx | {"ltx-auto-split": 12}, {"models": ["ltx"]})
        valid = ltx | {"ltx-seed": 0, "ltx-overlap": 49, "ltx-vae-decoder": "max", "ltx-large-canvas": False,
                       "upscale": "span", "upscale-height": 1440, "codec": "av1", "cq": 62,
                       "encoder-settings": "rc-lookahead=32,bf=4", "segments": "10-25,01:10-01:30.5"}
        args = capabilities.command("jasna", "w", "s", "o", raw, capabilities.validated(raw, valid), raw)
        self.assertIn("--no-ltx-large-canvas", args)
        self.assertEqual(args[args.index("--ltx-seed") + 1], "0")


class StorageTests(unittest.TestCase):
    def test_http_range(self):
        self.assertEqual(byte_range(None, 10), (0, 9))
        self.assertEqual(byte_range("bytes=-4", 10), (6, 9))
        self.assertEqual(byte_range("bytes=2-", 10), (2, 9))
        self.assertEqual(byte_range("bytes=2-14", 10), (2, 9))
        for value in ("bytes=-0", "bytes=10-", "bytes=4-3", "bytes=1-2,4-5", "bytes=-"):
            self.assertIsNone(byte_range(value, 10))

    def test_media_path_stays_under_root(self):
        with tempfile.TemporaryDirectory() as directory:
            mount = Path(directory) / "videos"
            mount.mkdir()
            (mount / "actual.mp4").write_bytes(b"video")
            (mount / "escape.mp4").symlink_to("/etc/passwd")
            with patch.object(media, "MEDIA", Path(directory)):
                with media.source_file({"mount": "videos"}, "actual.mp4") as fd:
                    self.assertEqual(os.read(fd, 5), b"video")
                for value in ("../actual.mp4", "escape.mp4", "/etc/passwd", "a\\..\\escape.mp4"):
                    with self.subTest(value=value), self.assertRaises((OSError, media.Invalid)):
                        with media.source_file({"mount": "videos"}, value):
                            pass

    def test_durable_sqlite_migrations(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(db, "DATA", Path(directory)):
            original = db.MIGRATIONS
            v1 = Path(directory) / "v1" / "client"
            v1.mkdir(parents=True)
            (v1 / "001_initial.sql").write_text((original / "client" / "001_initial.sql").read_text())
            with patch.object(db, "MIGRATIONS", v1.parent):
                db.migrate("client")
            with db.local() as sqlite:
                sqlite.execute("""INSERT INTO connections(id,name,url,token,timeout)
                                  VALUES ('old','Existing','https://example.test','test',25)""")
            db.migrate("client")
            db.migrate("client")
            with db.local() as sqlite:
                self.assertEqual(sqlite.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertEqual(sqlite.execute("SELECT count(*) FROM schema_version").fetchone()[0], 3)
                self.assertEqual(sqlite.execute("SELECT name,transfer_settings FROM connections").fetchone()[:],
                                 ("Existing", "{}"))
                with self.assertRaises(sqlite3.IntegrityError):
                    sqlite.execute("INSERT INTO sessions VALUES ('a','missing','csrf',1)")


class ReplacementTests(unittest.TestCase):
    def test_restart_after_atomic_exchange(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "media"
            root.mkdir()
            artifacts = base / "artifacts"
            artifacts.mkdir()
            original = root / "clip.mp4"
            original.write_bytes(b"original video")
            if os.geteuid() == 0:
                os.chown(original, 10001, 10001)
            original_owner = (original.stat().st_uid, original.stat().st_gid)
            vid, tid, jid = (uuid.uuid4().hex for _ in range(3))
            item = artifacts / (vid + ".mp4")
            item.write_bytes(b"edited video")
            original_info = media.identity(original.stat())
            row = {"aid": vid, "path": original.name, "result_ext": "mp4", "result_size": item.stat().st_size,
                   "result_sha": media.file_digest(item)}
            tx = {"id": tid, "job_id": jid, "stage": "planned", "mode": "replace", "destination": original.name,
                  "original": common.document(original_info), "original_sha": media.file_digest(original),
                  "staged": None}
            root_desc = {"mount": "media"}
            flags = []
            def persist(transaction, state, job_state=None, **fields):
                flags.append(state)
                transaction.update(stage=state, **fields)
            real_rename = replacement.rename
            def crash(*args):
                real_rename(*args)
                raise OSError("test interruption after filesystem exchange")
            with (patch.object(media, "MEDIA", base), patch.object(transfer, "ARTIFACTS", artifacts),
                  patch.object(replacement, "set_stage", side_effect=persist)):
                with patch.object(replacement, "rename", side_effect=crash), self.assertRaises(OSError):
                    replacement.finalize(tx, row, root_desc)
                self.assertEqual(tx["stage"], "staged")
                self.assertEqual((root / (".jrm-" + tid + ".backup")).read_bytes(), b"original video")
                self.assertEqual(original.read_bytes(), b"edited video")
                replacement.finalize(tx, row, root_desc)
                self.assertEqual(flags[-2:], ["committed", "cleaned"])
                self.assertEqual(list(root.iterdir()), [original])
                self.assertEqual((original.stat().st_uid, original.stat().st_gid), original_owner)


if __name__ == "__main__":
    unittest.main()
