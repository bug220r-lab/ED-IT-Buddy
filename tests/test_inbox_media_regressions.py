"""Inbox regressions using disposable archive and worker state."""
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from media_worker import archive, jobs
from media_worker.core import BuddyError, Engine


class InboxMediaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.store = root / "archive"
        self.engine = Engine(root / "worker", {"archive_root": str(self.store), "expected_host": ""})
        self.content = b"small fixture standing in for a large video"
        sha = hashlib.sha256(self.content).hexdigest()
        self.manifest = {"name": "demo.mp4", "bytes": len(self.content), "sha256": sha, "source": {"machine": "fixture"}}

    def upload(self, rid):
        manifest = dict(self.manifest)
        folder = Path(archive.begin(self.engine, {"request_id": rid, "manifest": manifest})["upload_directory"])
        (folder / "chunk-000000.part").write_bytes(self.content)
        params = {"request_id": rid, "index": 0, "bytes": manifest["bytes"], "sha256": manifest["sha256"]}
        chunk = archive.confirm(self.engine, params)
        archive.execute(self.engine, chunk)
        return folder, archive.finalize(self.engine, {"request_id": rid})

    def test_duplicate_receipt_releases_redundant_assembled_video(self):
        _, first = self.upload("a" * 32)
        original = archive.execute(self.engine, first)["archive_receipt"]
        folder, second = self.upload("b" * 32)
        duplicate = archive.execute(self.engine, second)["archive_receipt"]
        self.assertEqual(original["absolute_path"], duplicate["absolute_path"])
        self.assertEqual(Path(original["absolute_path"]).read_bytes(), self.content)
        self.assertEqual(list(folder.glob("assembled/video.*")), [])

    def test_retry_with_durable_receipt_releases_only_verified_redundant_assembly(self):
        folder, job = self.upload("c" * 32)
        receipt = archive.execute(self.engine, job)["archive_receipt"]
        assembled = folder / "assembled"
        assembled.mkdir(exist_ok=True)
        keep = assembled / "review.txt"
        keep.write_bytes(b"retain")
        payload = assembled / "video.mp4"
        payload.write_bytes(b"different")
        with self.assertRaises(BuddyError):
            archive.execute(self.engine, job)
        self.assertEqual(payload.read_bytes(), b"different")
        payload.write_bytes(self.content)
        canonical = Path(receipt["absolute_path"])
        canonical.write_bytes(b"?" * len(self.content))
        with self.assertRaises(BuddyError):
            archive.execute(self.engine, job)
        self.assertEqual(payload.read_bytes(), self.content)
        canonical.write_bytes(self.content)
        archive.execute(self.engine, job)
        self.assertFalse(payload.exists())
        self.assertEqual(keep.read_bytes(), b"retain")
        self.assertEqual(Path(receipt["absolute_path"]).read_bytes(), self.content)

    def test_interrupted_index_registration_resumes_from_the_durable_receipt(self):
        _, first = self.upload("d" * 32)
        archive.execute(self.engine, first)
        rid = "e" * 32
        folder, duplicate = self.upload(rid)
        with patch.object(self.engine, "register_asset", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                archive.execute(self.engine, duplicate)
        partial = archive.begin(self.engine, {"request_id": rid, "manifest": self.manifest})["receipt"]
        self.assertNotIn("index_job_id", partial)
        self.assertEqual(Path(partial["absolute_path"]).read_bytes(), self.content)
        self.assertEqual(archive.finalize(self.engine, {"request_id": rid})["job_id"], duplicate["job_id"])
        completed = archive.execute(self.engine, duplicate)["archive_receipt"]
        self.assertTrue(completed["index_job_id"])
        self.assertFalse(list(folder.glob("assembled/video.*")))
        self.assertFalse(list(folder.glob("chunk-*")))


    def test_inbox_preview_stops_at_playable_end_and_explicit_ranges_stay_strict(self):
        from contextlib import ExitStack
        source = Path(self.temp.name) / "preview-source.mp4"
        source.write_bytes(self.content)
        asset = "asset-" + self.manifest["sha256"]
        alias = {"bytes": len(self.content), "mtime_ns": source.stat().st_mtime_ns}
        params = {"asset_id": asset, "start_seconds": 0, "end_seconds": 10}
        job = {"job_id": "a" * 32, "params": params, "kind": "preview"}
        for duration, expected in ((5.0, 5.0), (13.0, 10.0)):
            with self.subTest(duration=duration), ExitStack() as mocks:
                mocks.enter_context(patch.object(self.engine, "asset_path", return_value=(source, alias)))
                mocks.enter_context(patch.object(jobs, "probe", return_value={"duration_seconds": duration, "audio_streams": []}))
                run = mocks.enter_context(patch.object(jobs, "tool"))
                verify = mocks.enter_context(patch.object(jobs, "verify", return_value={}))
                mocks.enter_context(patch.object(jobs, "artifact", side_effect=lambda *args, **fields: fields))
                job["params"] = params
                if duration < params["end_seconds"]:
                    with self.assertRaises(BuddyError) as error:
                        jobs.clip(self.engine, job)
                    self.assertEqual(error.exception.code, "invalid_range")
                job["params"] = dict(params, clamp_to_eof=True)
                self.engine.validate_params("preview", job["params"])
                with self.assertRaises(BuddyError):
                    self.engine.validate_params("extract", job["params"])
                result = jobs.clip(self.engine, job)["assets"][0]
                self.assertEqual((result["start_seconds"], result["end_seconds"]), (0, expected))
                argv = run.call_args.args[3]
                self.assertEqual(float(argv[argv.index("-t") + 1]), expected)
                self.assertEqual(verify.call_args.args[-1], expected)
