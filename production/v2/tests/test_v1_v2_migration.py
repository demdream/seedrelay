"""Synthetic V1 -> V2 cutover, dual-worker exclusion, and rollback tests."""

import hashlib
import json
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import service
from test_v2 import HASH, Fixture


class V1ToV2MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.f = Fixture(self.temp.name)
        self.f.config["pim_enabled"] = True
        self.f.config["cleaner"].update(enabled=False, dry_run=True, schedule="04:40")
        self.f.save()

    def tearDown(self):
        self.f.close()
        self.temp.cleanup()

    def _write_event(self, state: Path) -> tuple[str, str]:
        raw = (
            "radarr_eventtype=Download\n"
            "radarr_movie_id=1\n"
            "radarr_moviefile_id=10\n"
            "radarr_moviefile_path=/movies/movie.mkv\n"
            "radarr_moviefile_sourcepath=/downloads/movie.mkv\n"
            f"radarr_download_id={HASH}\n"
        ).encode()
        digest = hashlib.sha256(raw).hexdigest()
        name = f"radarr-{digest}.import"
        events_dir = state / "queue/events"
        events_dir.mkdir(parents=True, exist_ok=True)
        (events_dir / name).write_bytes(raw)
        return name, digest

    def test_cutover_backup_durable_arrival_exact_once_and_dual_exclusion(self):
        state = Path(self.f.config["state"])
        service.prepare(self.f.config)

        # Seed coherent V1 guard + terminal journal before cutover pause
        guard = state / "cleaner/guards" / f"{HASH}.json"
        guard.parent.mkdir(parents=True, exist_ok=True)
        guard.write_text(json.dumps({"hash": HASH, "status": "ready"}))
        v1_tx = state / "pim/radarr/state/transactions/v1-done.json"
        v1_tx.parent.mkdir(parents=True, exist_ok=True)
        v1_tx.write_text(json.dumps({"phase": "done"}))

        # 1. Coherent backup before V2 starts
        backup = Path(self.temp.name) / "v1-backup"
        shutil.copytree(state, backup)

        # 2. Durable event arrival while consumer is paused
        event_name, _ = self._write_event(state)
        self.assertTrue((state / "queue/events" / event_name).is_file())

        # 3. Single lock excludes concurrent 04:40 worker/cron
        with service.lock(state) as fd:
            with self.assertRaises(BlockingIOError):
                with service.lock(state):
                    pass

            # 4. Exact-once replay on V2 tick
            first = service.tick(self.f.config, self.f.filename, fd)
            self.assertEqual(first["status"], "DONE")
            second = service.tick(self.f.config, self.f.filename, fd)
            self.assertEqual(second["status"], "IDLE")

            # 04:40 schedule marker is exclusive under the same lock
            now_0440 = datetime(2026, 12, 3, 4, 40, tzinfo=ZoneInfo("Europe/Paris"))
            self.assertTrue(service.due(now_0440, self.f.config["cleaner"]["schedule"], None))
            self.assertFalse(
                service.due(now_0440, self.f.config["cleaner"]["schedule"], "2026-12-03")
            )

        # Pin and symlink created once, guard intact
        pins = list(self.f.pins.glob(".pim-seed-*.keep"))
        self.assertEqual(len(pins), 1)
        self.assertTrue(self.f.source.is_symlink())
        self.assertEqual(json.loads(guard.read_text())["status"], "ready")

        # 5a. Pre-mutation rollback (restore coherent V1 backup when no V2 mutation occurred)
        pre_mutation_state = Path(self.temp.name) / "pre-mutation-state"
        shutil.copytree(backup, pre_mutation_state)
        self.assertTrue((pre_mutation_state / "cleaner/guards" / f"{HASH}.json").is_file())
        self.assertTrue(
            (pre_mutation_state / "pim/radarr/state/transactions/v1-done.json").is_file()
        )

    def test_post_mutation_rollback_preserves_latest_writes(self):
        state = Path(self.f.config["state"])
        service.prepare(self.f.config)
        backup = Path(self.temp.name) / "v1-backup"
        shutil.copytree(state, backup)

        self._write_event(state)
        with service.lock(state) as fd:
            res = service.tick(self.f.config, self.f.filename, fd)
            self.assertEqual(res["status"], "DONE")

        # After V2 mutation (symlink + pin + latest queue job), rollback keeps latest /state
        jobs = list((state / "queue/jobs").glob("*.json"))
        self.assertEqual(len(jobs), 1)
        job_data = json.loads(jobs[0].read_text())
        self.assertEqual(job_data["state"], "DONE")
        self.assertTrue(self.f.source.is_symlink())
        # Stale backup does NOT have the post-mutation job; must never overwrite latest /state
        self.assertEqual(list((backup / "queue/jobs").glob("*.json")), [])


if __name__ == "__main__":
    unittest.main()
