"""Upload recovery checks; no network or Strava account needed."""
import contextlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import contribute as c


class FakeHub:
    base = "https://hub.invalid"

    def __init__(self):
        self.chunks = {}
        self.payloads = {}
        self.puts = []
        self.interrupt = None
        self.complete = False
        self.claims = 0

    def call(self, method, path, body=None, token=None):
        if method == "GET":
            return {"status": "active", "chunks": [dict(idx=idx, **chunk) for idx, chunk in self.chunks.items()]}
        if path == "/api/jobs":
            self.claims += 1
            return {"job_id": "test-job", "token": "test-token", "expires_in_hours": 48}
        if path.endswith("/chunks"):
            idx = body["idx"]
            if self.chunks.get(idx, {}).get("status") in ("uploaded", "pulled"):
                raise c.HubError(409, "chunk is already uploaded")
            self.chunks[idx] = {"status": "issued", "size": body["size"]}
            return {"url": str(idx), "headers": {}}
        if path.endswith("/uploaded"):
            idx = int(path.split("/")[-2])
            assert idx in self.payloads
            self.chunks[idx]["status"] = "uploaded"
            self.stop("accepted")
            return {"ok": True}
        if path.endswith("/complete"):
            assert body["chunks"] == len(self.chunks)
            assert all(chunk["status"] in ("uploaded", "pulled") for chunk in self.chunks.values())
            self.complete = True
            return {"status": "complete", "url": self.base}
        raise AssertionError(path)

    call_retrying = call

    def stop(self, point):
        if self.interrupt == point:
            self.interrupt = None
            raise KeyboardInterrupt

    def put(self, url, headers, path, size, label):
        with tarfile.open(path) as tar:
            names = tar.getnames()
        self.payloads[int(url)] = names
        self.puts.append((int(url), names))
        self.stop("put")


class UploadRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)
        self.hub = FakeHub()
        self.args = SimpleNamespace(skip_download=True, name="tester")
        self.work = self.out / ".contrib/6_33_22"
        self.tile = self.add_tile(11264)
        for mocked in (patch.object(c, "missing_tiles", return_value=[]), patch.object(c, "put", self.hub.put)):
            mocked.start()
            self.addCleanup(mocked.stop)
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)

    def add_tile(self, y):
        name = f"15/16896/{y}.png"
        path = self.out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x89PNG\r\n\x1a\n")
        return name

    def run_area(self):
        c.archive_area(6, 33, 22, self.args, self.hub, self.out, None)

    def interrupt_at(self, point):
        self.hub.interrupt = point
        with self.assertRaises(KeyboardInterrupt):
            self.run_area()

    def assert_finished(self):
        self.assertTrue(self.hub.complete)
        self.assertEqual(self.hub.claims, 1)
        self.assertTrue((self.work / c.DONE_FILE).exists())

    def test_confirmed_chunk_is_not_uploaded_again(self):
        self.interrupt_at("accepted")
        extra = self.add_tile(11265)
        self.run_area()
        self.assert_finished()
        self.assertEqual(self.hub.puts, [(0, [self.tile]), (1, [extra])])

    def test_unconfirmed_chunk_keeps_its_original_manifest(self):
        self.interrupt_at("put")
        extra = self.add_tile(11265)
        self.run_area()
        self.assert_finished()
        self.assertEqual(self.hub.puts, [(0, [self.tile]), (0, [self.tile]), (1, [extra])])

    def test_receipt_survives_owner_pulling_the_chunk(self):
        self.interrupt_at("accepted")
        self.hub.chunks[0]["status"] = "pulled"
        self.run_area()
        self.assert_finished()
        self.assertEqual(len(self.hub.puts), 1)

    def test_interruption_between_local_progress_updates(self):
        original = c.save_progress

        def stop_after_receipt(path, text):
            original(path, text)
            if path.name == c.UPLOADED_FILE:
                raise KeyboardInterrupt

        with patch.object(c, "save_progress", stop_after_receipt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_area()
        self.run_area()
        self.assert_finished()
        self.assertEqual(len(self.hub.puts), 1)

    def test_legacy_state_reuploads_unrecorded_files_at_a_new_index(self):
        self.interrupt_at("accepted")
        path = self.work / c.STATE_FILE
        state = json.loads(path.read_text())
        del state["pending"]  # state left by an older contributor script
        path.write_text(json.dumps(state))
        extra = self.add_tile(11265)
        self.run_area()
        self.assert_finished()
        self.assertEqual(self.hub.puts, [(0, [self.tile]), (1, [self.tile, extra])])

    def test_unrelated_hub_error_does_not_discard_the_reservation(self):
        self.interrupt_at("accepted")
        with patch.object(self.hub, "call_retrying", side_effect=c.HubError(401, "unauthorized")):
            with self.assertRaises(c.HubError):
                self.run_area()
        self.assertEqual(self.hub.claims, 1)
        self.assertTrue((self.work / c.STATE_FILE).exists())

    def test_failed_atomic_replace_keeps_old_progress(self):
        path = self.out / "progress.json"
        path.write_text('{"next_idx": 0}')
        with patch.object(c.os, "replace", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                c.save_progress(path, '{"next_idx": 1}')
        self.assertEqual(path.read_text(), '{"next_idx": 0}')
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["15", "progress.json"])


if __name__ == "__main__":
    unittest.main()
