"""Runs only in the built image: actual entrypoint, manifest, signals and latch."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from test_v2 import HASH, Fixture

ENTRY = Path("/opt/seedrelay/v2/service.py")


@unittest.skipUnless(ENTRY.exists(), "requires built SeedRelay V2 image")
class Image(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.f = Fixture(self.temp.name)
        self.f.config["cleaner"].update(enabled=False, dry_run=True, schedule="23:59")
        self.f.save()
        self.processes = []

    def tearDown(self):
        for proc in self.processes:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
        self.f.close()
        self.temp.cleanup()

    def launch(self, command="serve"):
        proc = subprocess.Popen(
            [sys.executable, str(ENTRY), command, "--config", str(self.f.filename)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.processes.append(proc)
        return proc

    def wait_file(self, path, proc):
        until = time.monotonic() + 10
        while time.monotonic() < until:
            if path.exists():
                return
            if proc.poll() is not None:
                self.fail(str(proc.communicate()))
            time.sleep(0.05)
        self.fail("entrypoint did not reach expected state")

    def test_real_entrypoint_manifest_graceful_stop_and_second_owner(self):
        self.assertNotEqual(os.geteuid(), 0)
        valid = self.launch("validate")
        out, err = valid.communicate(timeout=10)
        self.assertEqual(valid.returncode, 0, (out, err))
        self.assertEqual(json.loads(out)["status"], "valid")
        proc = self.launch()
        self.wait_file(Path(self.f.config["state"]) / "runtime/result.json", proc)
        second = self.launch()
        out2, _ = second.communicate(timeout=10)
        self.assertEqual(second.returncode, 1)
        self.assertIn(b"INSTANCE_ALREADY_ACTIVE", out2)
        proc.terminate()
        out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, (out, err))
        self.assertIn(b"stopped-at-boundary", out)
        events = [
            json.loads(line) for line in out.decode().splitlines() if line.strip().startswith("{")
        ]
        startup = next((e for e in events if e.get("event") == "startup"), None)
        self.assertIsNotNone(startup)
        self.assertEqual(startup["version"], "2.0.0-beta.1")
        self.assertEqual(startup["api_connectivity"], "unverified")
        self.assertEqual(self.f.posts, [])

    def test_fatal_queue_error_latches_off_across_restart(self):
        bad = Path(self.f.config["state"]) / "queue/jobs/corrupt.json"
        bad.write_text("{}")
        proc = self.launch()
        out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 1, (out, err))
        latch = Path(self.f.config["state"]) / "DISARMED.json"
        self.assertTrue(latch.exists())
        bad.unlink()
        again = self.launch()
        time.sleep(0.4)
        self.assertIsNone(again.poll())
        self.assertEqual(self.f.posts, [])
        again.terminate()
        again.communicate(timeout=10)
        self.assertTrue(latch.exists())

    def test_open_cleaner_transaction_blocks_pim_startup(self):
        pending = Path(self.f.config["state"]) / "cleaner/transaction.json"
        pending.parent.mkdir(parents=True, exist_ok=True)
        pending.write_text(json.dumps({"phase": "prepared"}))
        proc = self.launch()
        proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.f.posts, [])
        self.assertTrue((Path(self.f.config["state"]) / "DISARMED.json").exists())

    def test_engine_fatal_retains_running_transaction_owner(self):
        self.f.config["pim_enabled"] = True
        self.f.save()
        raw = (
            "radarr_eventtype=Download\nradarr_movie_id=1\nradarr_moviefile_id=10\n"
            "radarr_moviefile_path=/movies/movie.mkv\n"
            "radarr_moviefile_sourcepath=/downloads/movie.mkv\nradarr_download_id=" + HASH + "\n"
        ).encode()
        digest = hashlib.sha256(raw).hexdigest()
        name = "radarr-" + digest + ".import"
        job_id = hashlib.sha256(("radarr:" + digest).encode()).hexdigest()
        tx_id = hashlib.sha256((job_id + "|" + name).encode()).hexdigest()
        state = Path(self.f.config["state"])
        (state / "queue/events" / name).write_bytes(raw)
        job = {
            "id": job_id,
            "app": "radarr",
            "state": "RUNNING",
            "events": [name],
            "completed": [],
            "batch": [name],
            "txId": tx_id,
            "attempts": 0,
        }
        job_file = state / "queue/jobs" / (job_id + ".json")
        job_file.write_text(json.dumps(job))
        # Owned but unsupported journal: the real engine must fail closed without
        # demoting RUNNING and thereby losing the transaction's recovery owner.
        tx_file = state / "pim/radarr/state/transactions" / ("v34-" + tx_id + ".json")
        tx_file.write_text(json.dumps({"phase": "prepared", "pinStorageVersion": 1}))
        before = tx_file.read_bytes()
        proc = self.launch()
        out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 1, (out, err))
        self.assertEqual(json.loads(job_file.read_text()), job)
        self.assertEqual(tx_file.read_bytes(), before)
        self.assertTrue((state / "DISARMED.json").exists())
        self.assertEqual(self.f.posts, [])
        self.assertTrue(self.f.source.is_file())
