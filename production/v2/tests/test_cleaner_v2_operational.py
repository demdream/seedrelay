"""Operational Cleaner V2 tests under the December 3 contract (no ExternalExclusionContract).

Verifies that qBit deregistration (deleteFiles=false exclusively, durable .torrent export)
AND revalidated disk/pin/guard cleanup (engine.filesystem_stage(..., external_exclusion=False))
are operational, with transactional journal/resume, PIM queue/pin/media/inode/reference checks,
and deduplicated secret-free critical alerts.
"""

import copy
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import service  # noqa: E402
from backend import engine  # noqa: E402
from cleaning import run  # noqa: E402
from test_v2 import HASH, Fixture  # noqa: E402


def make_user_owned_tempdir():
    base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    temp = tempfile.TemporaryDirectory(dir=base)
    os.chown(temp.name, -1, os.getegid())
    return temp


class CleanerV2OperationalTests(unittest.TestCase):
    def setUp(self):
        self.temp = make_user_owned_tempdir()
        self.addCleanup(self.temp.cleanup)
        self.f = Fixture(self.temp.name)
        self.addCleanup(self.f.close)

    def test_nominal_qbit_apply_exports_torrent_deletes_registration_only_and_terminates(self):
        pin, guard = self.f.pin()
        before_media = engine.sig(self.f.target)

        completed = service.run_scheduled_cleaner(self.f.config)
        self.assertEqual(completed, 1)
        self.assertEqual(self.f.ts, [])
        self.assertEqual(
            [d for p, d in self.f.posts if p.endswith("/delete")],
            [{"hashes": [HASH], "deleteFiles": ["false"]}],
        )

        export_file = Path(self.f.config["state"]) / "cleaner" / f"{HASH}.torrent"
        self.assertTrue(export_file.is_file())
        self.assertEqual(stat.S_IMODE(export_file.stat().st_mode), 0o600)
        self.assertTrue(export_file.read_bytes().startswith(b"d"))

        self.assertEqual(engine.sig(self.f.target), before_media)
        self.assertFalse(pin.exists())
        self.assertFalse(self.f.source.exists())
        self.assertEqual(engine.read(guard)["status"], "retired")

        latest = engine.read(Path(self.f.config["state"]) / "cleaner/latest-audit.json")
        self.assertEqual(latest["mode"], "audit")
        self.assertEqual(latest["selected"], 0)

    def test_thresholds_and_exclusions_keep_hashes_and_protect_categories(self):
        self.f.pin()
        before_media = engine.sig(self.f.target)

        # keep_hashes excludes torrent.
        self.f.config["cleaner"]["keep_hashes"] = [HASH]
        self.assertEqual(run(self.f.backend(), True)["selected"], 0)
        self.assertEqual(self.f.posts, [])
        self.f.config["cleaner"]["keep_hashes"] = []

        # protect_categories excludes torrent.
        self.f.config["cleaner"]["protect_categories"] = ["movies"]
        self.assertEqual(run(self.f.backend(), True)["selected"], 0)
        self.assertEqual(self.f.posts, [])
        self.f.config["cleaner"]["protect_categories"] = []

        # Below min_ratio and min_seed_days excludes torrent.
        self.f.ts[0]["ratio"] = 0.5
        self.f.ts[0]["seeding_time"] = 86400
        self.assertEqual(run(self.f.backend(), True)["selected"], 0)
        self.assertEqual(self.f.posts, [])
        self.assertEqual(engine.sig(self.f.target), before_media)

    def test_orphan_group_without_torrents_cleans_eligible_disk_entry_and_preserves_media(self):
        self.f.ts = []
        self.f.config["cleaner"]["orphans"] = True
        row = self.f.backend().databases()[0]["radarr"][0]
        identity = dict(
            zip(("dev", "ino", "size", "mtime_ns"), engine.sig(self.f.source), strict=True)
        )
        record = {
            "status": "SUPERSEDED",
            "phase": "COMMITTED",
            "app": "radarr",
            "events": [
                {
                    "source": str(self.f.source),
                    "sourceIdentity": identity,
                    "oldTarget": str(self.f.media / "absent-old.mkv"),
                    "replacements": [
                        {"entityId": 1, "newFileId": row["file"], "newPath": row["path"]}
                    ],
                }
            ],
        }
        engine.durable(Path(self.f.config["state"]) / "pim/state/orphans-v3.2/proof.json", record)
        before_media = engine.sig(self.f.target)

        report = run(self.f.backend(), True)
        self.assertEqual(report["mode"], "completed")
        self.assertEqual(report["disk_cleanup"], "completed")
        self.assertEqual(report["removed_torrents"], 0)
        self.assertEqual(report["removed_entries"], 1)
        self.assertFalse(self.f.source.exists())
        self.assertEqual(engine.sig(self.f.target), before_media)
        self.assertEqual(self.f.posts, [])

    def test_crossseed_race_before_last_revalidation_blocks_qbit_delete(self):
        pin, _ = self.f.pin()
        before_media = engine.sig(self.f.target)

        def add_crossseed():
            extra = copy.deepcopy(self.f.ts[0])
            extra["hash"] = "c" * 40
            self.f.ts.append(extra)

        self.f.on_stop = add_crossseed
        with self.assertRaisesRegex(engine.Block, "QBIT_STRUCTURE_CHANGED"):
            run(self.f.backend(), True)
        self.assertFalse(any(p.endswith("/delete") for p, _ in self.f.posts))
        self.assertEqual(len(self.f.ts), 2)
        self.assertTrue(pin.exists())
        self.assertEqual(engine.sig(self.f.target), before_media)

    def test_crossseed_after_last_revalidation_before_delete_preserves_media(self):
        pin, _ = self.f.pin()
        before_media = engine.sig(self.f.target)
        backend = self.f.backend()
        original_request = backend.http.request
        injected = False

        def inject_late_crossseed_right_before_delete(url, headers=None, data=None):
            nonlocal injected
            if url.endswith("/api/v2/torrents/delete") and not injected:
                extra = copy.deepcopy(self.f.ts[0])
                extra["hash"] = "c" * 40
                self.f.ts.append(extra)
                injected = True
            return original_request(url, headers=headers, data=data)

        backend.http.request = inject_late_crossseed_right_before_delete
        with self.assertRaisesRegex(engine.Block, "NEW_TORRENT_REFERENCE"):
            run(backend, True)

        self.assertTrue(injected)
        # Only eligible HASH was removed with deleteFiles=false; late cross-seed and media survive.
        self.assertEqual([t["hash"] for t in self.f.ts], ["c" * 40])
        self.assertTrue(pin.exists())
        self.assertTrue(self.f.source.is_symlink())
        self.assertEqual(engine.sig(self.f.target), before_media)

    def test_inode_swap_before_delete_blocks_without_mutation(self):
        self.f.source.unlink()
        os.link(self.f.target, self.f.source)
        pin, _ = self.f.pin()
        os.unlink(pin)
        os.link(self.f.target, pin)
        self.f.source.unlink()
        os.link(self.f.target, self.f.source)
        before_media = engine.sig(self.f.target)

        def swap_source_inode():
            tmp_new = self.f.download / ".external-swap"
            tmp_new.write_bytes(b"swapped-media-content!!")
            os.replace(tmp_new, self.f.source)

        self.f.on_stop = swap_source_inode
        with self.assertRaisesRegex(engine.Block, "FILESYSTEM_CHANGED|REFERENCE_GRAPH_INCOMPLETE"):
            run(self.f.backend(), True)
        self.assertFalse(any(p.endswith("/delete") for p, _ in self.f.posts))
        self.assertEqual(self.f.source.read_bytes(), b"swapped-media-content!!")
        self.assertEqual(engine.sig(self.f.target), before_media)

    def test_media_disappearance_before_delete_blocks_and_pin_preserved(self):
        pin, _ = self.f.pin()

        def remove_media():
            self.f.target.unlink()

        self.f.on_stop = remove_media
        with self.assertRaises((engine.Block, FileNotFoundError)):
            run(self.f.backend(), True)
        self.assertFalse(any(p.endswith("/delete") for p, _ in self.f.posts))
        # Pin still holds the last copy of the media safely on disk.
        self.assertTrue(pin.exists())

    def test_unknown_references_block_apply_without_mutations(self):
        pin, _ = self.f.pin()
        before_media = engine.sig(self.f.target)

        # Unknown hardlink
        alias = self.f.root / "unknown-alias.mkv"
        os.link(pin, alias)
        self.assertEqual(run(self.f.backend(), True)["selected"], 0)
        self.assertEqual(self.f.posts, [])
        alias.unlink()

        # Unresolved symlink in Downloads
        bad_link = self.f.download / "dangling.mkv"
        bad_link.symlink_to("/nonexistent/outside.mkv")
        report = run(self.f.backend(), True)
        self.assertEqual(report["selected"], 0)
        self.assertTrue(report["errors"])
        self.assertEqual(self.f.posts, [])
        self.assertEqual(engine.sig(self.f.target), before_media)

    def test_uncertain_api_delete_response_reconciles_absent_and_blocks_present(self):
        import http.client

        pin, _ = self.f.pin()
        before_media = engine.sig(self.f.target)

        # Case 1: lost HTTP response after qBit actually deleted the torrent -> reconciles cleanly.
        self.f.drop_delete = True
        res = run(self.f.backend(), True)
        self.assertEqual(res["mode"], "completed")
        self.assertEqual(res["disk_cleanup"], "completed")
        self.assertEqual(res["removed_torrents"], 1)
        self.assertEqual(res["removed_entries"], 2)
        self.assertEqual(sum(p.endswith("/delete") for p, _ in self.f.posts), 1)
        self.assertFalse(pin.exists())
        self.assertEqual(engine.sig(self.f.target), before_media)

        # Re-seed pin and source for case 2 after case 1 cleaned them.
        if not self.f.source.exists():
            self.f.source.symlink_to(self.f.target)
        pin, _ = self.f.pin()

        # Case 2: lost HTTP response while torrent remains present -> MUTATION_UNRECONCILED,
        # then resume refuses to guess (DELETE_OUTCOME_REQUIRES_REVIEW), or reconciles once absent.
        self.f.posts.clear()
        self.f.drop_delete = False
        readded = copy.deepcopy(self.f.ts[0] if self.f.ts else {})
        if not readded:
            # Re-seed fixture torrent for case 2.
            self.f.ts = [
                {
                    "hash": HASH,
                    "name": "synthetic",
                    "save_path": str(self.f.download),
                    "state": "stalledUP",
                    "progress": 1,
                    "ratio": 1.5,
                    "seeding_time": 31 * 86400,
                    "upspeed": 0,
                    "force_start": False,
                    "category": "movies",
                    "auto_tmm": True,
                    "amount_left": 0,
                    "content_path": str(self.f.source),
                    "tags": "",
                    "files": [
                        {
                            "index": 0,
                            "name": "movie.mkv",
                            "size": self.f.target.stat().st_size,
                            "priority": 1,
                            "progress": 1,
                        }
                    ],
                }
            ]
        backend = self.f.backend()
        original_request = backend.http.request

        def drop_before_delete_applied(url, headers=None, data=None):
            if url.endswith("/api/v2/torrents/delete"):
                raise http.client.RemoteDisconnected("simulated lost response before delete")
            return original_request(url, headers=headers, data=data)

        backend.http.request = drop_before_delete_applied
        with self.assertRaisesRegex(engine.Block, "MUTATION_UNRECONCILED"):
            run(backend, True)
        tx = engine.read(Path(self.f.config["state"]) / "cleaner/transaction.json")
        self.assertEqual(tx["phase"], "prepared")
        self.assertEqual(tx["delete_intent"], HASH)

        with self.assertRaisesRegex(engine.Block, "DELETE_OUTCOME_REQUIRES_REVIEW"):
            run(self.f.backend(), "resume")

        # Once the operator/qBit confirms the torrent is absent, resume reconciles cleanly.
        self.f.ts.clear()
        resumed = run(self.f.backend(), "resume")
        self.assertEqual(resumed["mode"], "completed")
        self.assertEqual(resumed["disk_cleanup"], "completed")
        self.assertEqual(resumed["removed_torrents"], 1)
        self.assertEqual(resumed["removed_entries"], 2)
        self.assertFalse(pin.exists())
        self.assertEqual(engine.sig(self.f.target), before_media)

    def test_crash_after_api_stage_resumes_cleanly_and_completes_disk_cleanup(self):
        pin, guard = self.f.pin()
        before_media = engine.sig(self.f.target)
        original_remaining = engine.remaining_references

        def crash_after_api(*args, **kwargs):
            original_remaining(*args, **kwargs)
            raise RuntimeError("SIMULATED_CRASH_AFTER_API")

        engine.remaining_references = crash_after_api
        try:
            with self.assertRaisesRegex(RuntimeError, "SIMULATED_CRASH_AFTER_API"):
                run(self.f.backend(), True)
        finally:
            engine.remaining_references = original_remaining

        tx = engine.read(Path(self.f.config["state"]) / "cleaner/transaction.json")
        self.assertEqual(tx["phase"], "torrents_removed")
        self.assertIsNone(tx.get("unlink_intent"))

        resumed = run(self.f.backend(), "resume")
        self.assertEqual(resumed["mode"], "completed")
        self.assertEqual(resumed["disk_cleanup"], "completed")
        self.assertEqual(resumed["removed_entries"], 2)
        self.assertFalse(pin.exists())
        self.assertEqual(engine.read(guard)["status"], "retired")
        self.assertEqual(engine.sig(self.f.target), before_media)

    def test_last_link_refusal_when_media_disappears_before_pin_unlink(self):
        pin, _ = self.f.pin()
        original_unlink_safe = engine.unlink_safe
        deleted_media = False

        def drop_media_before_pin_unlink(path, expected, missing_allowed=False):
            nonlocal deleted_media
            if path == str(pin) and not deleted_media:
                # Simulate media disappearing before pin unlink is reached;
                # Revalidator / media_proof runs right before unlink_safe(pin).
                pass
            return original_unlink_safe(path, expected, missing_allowed)

        # If media is removed after api_stage and before filesystem_stage unlinks pin:
        original_remaining = engine.remaining_references

        def drop_media_after_api(*args, **kwargs):
            original_remaining(*args, **kwargs)
            self.f.target.unlink()

        engine.remaining_references = drop_media_after_api
        try:
            with self.assertRaises((engine.Block, FileNotFoundError)):
                run(self.f.backend(), True)
        finally:
            engine.remaining_references = original_remaining
        self.assertTrue(pin.exists())

    def test_anomaly_disarm_spools_deduplicated_secret_free_critical_alert(self):
        import json

        from notifications import enqueue

        self.f.config["notifications"]["enabled"] = True
        journal = Path(self.f.config["state"]) / "cleaner/transaction.json"
        engine.durable(
            journal,
            {
                "id": "seedrelay-v2-test-tx",
                "phase": "torrents_removed",
                "groups": [{"hashes": [HASH]}],
                "unlink_intent": str(self.f.download / "movie.mkv"),
                "unlinked": [],
            },
        )
        service.disarm(self.f.config, "FILESYSTEM_CHANGED")
        pending = list(
            (Path(self.f.config["state"]) / "notifications/pending").glob("critical-*.json")
        )
        self.assertEqual(len(pending), 1)
        payload = json.loads(pending[0].read_text())
        self.assertEqual(payload["severity"], "alert")
        self.assertIn("FILESYSTEM_CHANGED", payload["message"])
        self.assertIn("seedrelay-v2-test-tx", payload["message"])
        self.assertIn("unlink (movie.mkv)", payload["message"])
        self.assertIn("Revue manuelle requise", payload["message"])
        self.assertNotIn("secret", payload["message"].lower())

        # Deduplicated: same code + transaction + blocked_action does not create a second alert.
        self.assertFalse(
            enqueue(
                self.f.config,
                "critical",
                code="FILESYSTEM_CHANGED",
                context={
                    "transaction": "seedrelay-v2-test-tx",
                    "group": f"1 groupe(s) ({HASH[:12]})",
                    "blocked_action": "unlink (movie.mkv)",
                },
            )
        )

    def test_pim_queue_and_guard_protections_block_apply(self):
        pin, guard = self.f.pin()
        before_media = engine.sig(self.f.target)

        # Unsafe guard mode blocks before any qBit mutation.
        guard.chmod(0o644)
        with self.assertRaisesRegex(engine.Block, "UNSAFE_GUARD_MODE"):
            run(self.f.backend(), True)
        self.assertEqual(self.f.posts, [])
        guard.chmod(0o600)

        # Active PIM job blocks before any qBit mutation.
        job_path = Path(self.f.config["state"]) / "queue/jobs" / ("1" * 64 + ".json")
        engine.durable(job_path, {"id": "1" * 64, "state": "RUNNING", "events": []})
        with self.assertRaisesRegex(engine.Block, "PIM_QUEUE_NOT_DRAINED"):
            run(self.f.backend(), True)
        self.assertEqual(self.f.posts, [])
        self.assertTrue(pin.exists())
        self.assertEqual(engine.sig(self.f.target), before_media)

    def test_revalidator_blocks_when_old_target_reappears_making_orphan_proof_unknown(self):
        self.f.config["cleaner"]["orphans"] = True
        self.f.ts.clear()
        orphan_dir = Path(self.f.config["state"]) / "pim/state/orphans-v3.2"
        orphan_dir.mkdir(parents=True, exist_ok=True)
        old_target = self.f.media / "Old.Movie.2020.mkv"
        src_stat = self.f.source.stat()
        engine.durable(
            orphan_dir / "orphan-1.json",
            {
                "app": "radarr",
                "status": "SUPERSEDED",
                "phase": "COMMITTED",
                "events": [
                    {
                        "source": str(self.f.source),
                        "sourceIdentity": {
                            "dev": src_stat.st_dev,
                            "ino": src_stat.st_ino,
                            "size": src_stat.st_size,
                            "mtime_ns": src_stat.st_mtime_ns,
                        },
                        "oldTarget": str(old_target),
                        "replacements": [
                            {
                                "entityId": 1,
                                "newFileId": 10,
                                "newPath": str(self.f.target),
                            }
                        ],
                    }
                ],
            },
        )
        # Re-create old_target right before filesystem_stage unlinks source.
        original_remaining = engine.remaining_references

        def reappear_old_target(t, j):
            original_remaining(t, j)
            old_target.write_bytes(b"reappeared-old-target")

        engine.remaining_references = reappear_old_target
        try:
            with self.assertRaisesRegex(engine.Block, "FILESYSTEM_CHANGED"):
                run(self.f.backend(), True)
        finally:
            engine.remaining_references = original_remaining
        self.assertTrue(self.f.source.exists())

    def test_revalidator_allows_valid_superseded_multi_alias_after_pin_unlink(self):
        pin, guard = self.f.pin()
        # Make the node superseded (different fileId in Radarr, no media alias on this inode).
        self.f.target.unlink()
        new_media = self.f.media / "Movie.2020.Repack.mkv"
        new_media.write_bytes(b"new-release-bytes")
        self.f.movies[0]["movieFile"].update(
            id=99, path="/movies/Movie.2020.Repack.mkv", size=new_media.stat().st_size
        )
        # Ensure pin is unlinked while self.f.source still survives, triggering Revalidator mid-way.
        result = run(self.f.backend(), True)
        self.assertEqual(result["mode"], "completed")
        self.assertFalse(pin.exists())
        self.assertFalse(self.f.source.exists())
        self.assertEqual(engine.read(guard)["status"], "retired")
        self.assertTrue(new_media.exists())

    def test_pim_import_pending_after_retire_guard_keeps_journal_resumable(self):
        pin, guard = self.f.pin()
        before_media = engine.sig(self.f.target)
        event_path = Path(self.f.config["state"]) / "queue/events/sonarr-evt-1.import"
        original_retire = engine.retire_guard

        def activate_pim_after_retire(*args):
            original_retire(*args)
            engine.durable(event_path, {"id": "evt-1", "type": "Download"})

        engine.retire_guard = activate_pim_after_retire
        try:
            with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
                run(self.f.backend(), True)
        finally:
            engine.retire_guard = original_retire

        jp = Path(self.f.config["state"]) / "cleaner/transaction.json"
        tx = engine.read(jp)
        self.assertEqual(tx["phase"], "torrents_removed")
        archive = Path(self.f.config["state"]) / "cleaner/transactions" / f"{tx['id']}.json"
        self.assertFalse(archive.exists())
        self.assertFalse(pin.exists())
        self.assertEqual(engine.read(guard)["status"], "retired")

        # Resume idempotently without deleting the pending PIM event.
        # No second DELETE; archive and commit succeed.
        self.assertTrue(event_path.exists())
        posts_before = len(self.f.posts)
        resumed = run(self.f.backend(), "resume")
        self.assertEqual(resumed["mode"], "completed")
        self.assertEqual(len(self.f.posts), posts_before)
        self.assertTrue(event_path.exists())
        self.assertEqual(engine.read(jp)["phase"], "done")
        self.assertEqual(engine.read(archive)["phase"], "done")
        self.assertEqual(engine.sig(self.f.target), before_media)

    def _make_radarr_import_event(self, movie_id, file_id, movie_path, source_path, dl_hash):
        raw = (
            "radarr_eventtype=Download\n"
            f"radarr_movie_id={movie_id}\n"
            f"radarr_moviefile_id={file_id}\n"
            f"radarr_moviefile_path={movie_path}\n"
            f"radarr_moviefile_sourcepath={source_path}\n"
            f"radarr_download_id={dl_hash}\n"
        ).encode()
        import hashlib

        name = f"radarr-{hashlib.sha256(raw).hexdigest()}.import"
        event_path = Path(self.f.config["state"]) / "queue/events" / name
        event_path.write_bytes(raw)
        return event_path

    def _add_second_radarr_movie_for_pim(self, dl_hash="d" * 40):
        other_media = self.f.media / "Other.Movie.2024.mkv"
        other_media.write_bytes(b"other-synthetic-movie-bytes")
        other_dl = self.f.download / "Other.Movie.2024.mkv"
        other_dl.write_bytes(other_media.read_bytes())
        self.f.movies.append(
            {
                "id": 2,
                "path": "/movies",
                "hasFile": True,
                "movieFile": {
                    "id": 20,
                    "path": "/movies/Other.Movie.2024.mkv",
                    "relativePath": "Other.Movie.2024.mkv",
                    "size": other_media.stat().st_size,
                },
            }
        )
        other_torrent = copy.deepcopy(self.f.ts[0])
        other_torrent.update(
            hash=dl_hash,
            name="Other.Movie.2024",
            content_path=str(other_dl),
            ratio=0.1,
            seeding_time=60,
            files=[
                {
                    "index": 0,
                    "name": "Other.Movie.2024.mkv",
                    "size": other_media.stat().st_size,
                    "priority": 1,
                    "progress": 1,
                }
            ],
        )
        self.f.ts.append(other_torrent)
        return other_media, other_dl, dl_hash

    def test_h1_unrelated_import_during_filesystem_stage_reconciles_via_resume_then_pim_runs_once(
        self,
    ):
        from unittest.mock import patch

        pin, guard = self.f.pin()
        before_media = engine.sig(self.f.target)
        other_media, other_dl, other_hash = self._add_second_radarr_movie_for_pim()
        self.f.config["pim_enabled"] = True
        self.f.save()
        service.prepare(self.f.config)

        # Simulate an unrelated Arr import right after qBit DELETE, before disk unlink.
        original_remaining = engine.remaining_references
        injected = False
        event_path = None

        def arr_import_after_api_stage(t, j):
            nonlocal injected, event_path
            original_remaining(t, j)
            if not injected:
                injected = True
                event_path = self._make_radarr_import_event(
                    2,
                    20,
                    "/movies/Other.Movie.2024.mkv",
                    "/downloads/Other.Movie.2024.mkv",
                    other_hash,
                )

        engine.remaining_references = arr_import_after_api_stage
        try:
            with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
                run(self.f.backend(), True)
        finally:
            engine.remaining_references = original_remaining

        self.assertTrue(injected)
        self.assertIsNotNone(event_path)
        self.assertTrue(event_path.is_file())
        jp = Path(self.f.config["state"]) / "cleaner/transaction.json"
        self.assertEqual(engine.read(jp)["phase"], "torrents_removed")
        self.assertTrue(pin.exists())
        self.assertTrue(self.f.source.is_symlink())

        # `serve` must fail closed while Cleaner journal is open.
        with (
            patch.object(service, "verify_image"),
            patch.object(sys, "argv", ["service.py", "serve", "--config", str(self.f.filename)]),
        ):
            with self.assertRaisesRegex(service.Block, "CLEANER_RECOVERY_REQUIRED"):
                service.main()

        # Explicit CLI resume reconciles Cleaner without deleting the .import event.
        posts_before = len(self.f.posts)
        with (
            patch.object(service, "verify_image"),
            patch.object(sys, "argv", ["service.py", "resume", "--config", str(self.f.filename)]),
        ):
            service.main()

        self.assertEqual(len(self.f.posts), posts_before)
        self.assertEqual(engine.read(jp)["phase"], "done")
        self.assertFalse(pin.exists())
        self.assertFalse(self.f.source.exists())
        self.assertEqual(engine.read(guard)["status"], "retired")
        self.assertEqual(engine.sig(self.f.target), before_media)
        self.assertTrue(event_path.is_file())

        # Once Cleaner journal is closed, PIM processes the preserved .import event exactly once.
        with service.lock(self.f.config["state"]) as fd:
            first_tick = service.tick(self.f.config, self.f.filename, fd)
            second_tick = service.tick(self.f.config, self.f.filename, fd)
        self.assertEqual(first_tick["status"], "DONE")
        self.assertEqual(second_tick["status"], "IDLE")
        self.assertTrue(other_dl.is_symlink())
        self.assertEqual(other_media.stat().st_nlink, 2)

    def test_h1_import_before_delete_rolls_back_on_resume_then_pim_runs_once(self):
        self.f.pin()
        other_media, other_dl, other_hash = self._add_second_radarr_movie_for_pim()
        self.f.config["pim_enabled"] = True
        self.f.save()
        service.prepare(self.f.config)

        event_path = None

        def arr_import_on_stop():
            nonlocal event_path
            event_path = self._make_radarr_import_event(
                2, 20, "/movies/Other.Movie.2024.mkv", "/downloads/Other.Movie.2024.mkv", other_hash
            )

        self.f.on_stop = arr_import_on_stop
        with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
            run(self.f.backend(), True)

        self.assertFalse(any(p.endswith("/delete") for p, _ in self.f.posts))
        jp = Path(self.f.config["state"]) / "cleaner/transaction.json"
        self.assertEqual(engine.read(jp)["phase"], "prepared")
        self.assertTrue(event_path.is_file())

        # Explicit resume rolls back the un-deleted prepared tx and restarts stopped torrent.
        resumed = run(self.f.backend(), "resume")
        self.assertEqual(resumed["mode"], "rolled_back")
        self.assertEqual(resumed["removed_torrents"], 0)
        self.assertEqual(engine.read(jp)["phase"], "done")
        self.assertFalse(any(p.endswith("/delete") for p, _ in self.f.posts))
        self.assertTrue(any(p.endswith("/start") for p, _ in self.f.posts))
        self.assertEqual(self.f.ts[0]["state"], "stalledUP")
        self.assertTrue(event_path.is_file())

        # PIM then processes the event exactly once.
        with service.lock(self.f.config["state"]) as fd:
            self.assertEqual(service.tick(self.f.config, self.f.filename, fd)["status"], "DONE")
            self.assertEqual(service.tick(self.f.config, self.f.filename, fd)["status"], "IDLE")
        self.assertTrue(other_dl.is_symlink())
        self.assertEqual(other_media.stat().st_nlink, 2)

    def test_h1_conflicting_import_for_open_journal_stays_fail_closed_on_resume(self):
        pin, guard = self.f.pin()
        original_remaining = engine.remaining_references
        injected = False

        def conflicting_import_after_api(t, j):
            nonlocal injected
            original_remaining(t, j)
            if not injected:
                injected = True
                self._make_radarr_import_event(
                    1, 10, "/movies/movie.mkv", "/downloads/movie.mkv", HASH
                )

        engine.remaining_references = conflicting_import_after_api
        try:
            with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
                run(self.f.backend(), True)
        finally:
            engine.remaining_references = original_remaining

        with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
            run(self.f.backend(), "resume")
        self.assertTrue(pin.exists())
        self.assertTrue(self.f.source.is_symlink())
        self.assertEqual(engine.read(guard)["status"], "ready")

    def test_h1_empty_or_unmapped_import_paths_fail_closed_on_resume(self):
        pin, guard = self.f.pin()
        original_remaining = engine.remaining_references
        injected = False
        event_path = None

        def inject_empty_path_import(t, j):
            nonlocal injected, event_path
            original_remaining(t, j)
            if not injected:
                injected = True
                event_path = self._make_radarr_import_event(2, 20, "", "", "d" * 40)

        engine.remaining_references = inject_empty_path_import
        try:
            with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
                run(self.f.backend(), True)
        finally:
            engine.remaining_references = original_remaining

        self.assertTrue(event_path.is_file())
        with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
            run(self.f.backend(), "resume")
        self.assertTrue(pin.exists())
        self.assertTrue(self.f.source.is_symlink())
        self.assertEqual(engine.read(guard)["status"], "ready")
        self.assertTrue(event_path.is_file())

        # Replace with unmapped media path -> still fails closed on resume without unlinking.
        event_path.unlink()
        unmapped_event = self._make_radarr_import_event(
            2, 20, "/outside/Other.Movie.2024.mkv", "/downloads/Other.Movie.2024.mkv", "d" * 40
        )
        with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
            run(self.f.backend(), "resume")
        self.assertTrue(pin.exists())
        self.assertTrue(self.f.source.is_symlink())
        self.assertEqual(engine.read(guard)["status"], "ready")
        self.assertTrue(unmapped_event.is_file())

    def test_h2_chained_symlinks_block_conservatively_before_any_mutation(self):
        # a.mkv -> pin, b.mkv -> a.mkv (alphabetical unlink order would break b.mkv)
        pin, guard = self.f.pin()
        before_media = engine.sig(self.f.target)
        link_a = self.f.download / "a.mkv"
        self.f.source.rename(link_a)
        self.f.ts[0]["content_path"] = str(link_a)
        self.f.ts[0]["files"][0]["name"] = "a.mkv"

        link_b = self.f.download / "b.mkv"
        link_b.symlink_to("a.mkv")
        torrent_b = copy.deepcopy(self.f.ts[0])
        torrent_b["hash"] = "c" * 40
        torrent_b["content_path"] = str(link_b)
        torrent_b["files"][0]["name"] = "b.mkv"
        self.f.ts.append(torrent_b)

        report = run(self.f.backend(), True)
        self.assertEqual(report["mode"], "audit")
        self.assertEqual(report["selected"], 0)
        self.assertEqual(len(report["groups"]), 1)
        self.assertIn("SYMLINK_CHAIN_UNSUPPORTED", report["groups"][0]["reasons"])
        self.assertEqual(self.f.posts, [])
        self.assertTrue(link_a.is_symlink())
        self.assertTrue(link_b.is_symlink())
        self.assertTrue(pin.exists())
        self.assertEqual(engine.read(guard)["status"], "ready")
        self.assertEqual(engine.sig(self.f.target), before_media)

    def test_h2_independent_symlinks_to_same_pin_remain_eligible(self):
        pin, guard = self.f.pin()
        before_media = engine.sig(self.f.target)
        link_b = self.f.download / "z-cross.mkv"
        link_b.symlink_to(pin)
        torrent_b = copy.deepcopy(self.f.ts[0])
        torrent_b["hash"] = "c" * 40
        torrent_b["content_path"] = str(link_b)
        torrent_b["files"][0]["name"] = "z-cross.mkv"
        self.f.ts.append(torrent_b)

        result = run(self.f.backend(), True)
        self.assertEqual(result["mode"], "completed")
        self.assertEqual(result["removed_torrents"], 2)
        self.assertFalse(self.f.source.exists())
        self.assertFalse(link_b.exists())
        self.assertFalse(pin.exists())
        self.assertEqual(engine.read(guard)["status"], "retired")
        self.assertEqual(engine.sig(self.f.target), before_media)

    def test_h3_partial_or_maltyped_qbit_metadata_fails_closed_while_empty_valid_accepted(self):
        pin, guard = self.f.pin()
        before_media = engine.sig(self.f.target)

        # Valid empty strings for category and tags are accepted in audit and apply.
        self.f.ts[0]["category"] = ""
        self.f.ts[0]["tags"] = ""
        audit = run(self.f.backend(), False)
        self.assertEqual(audit["selected"], 1)

        invalid_mutations = [
            ("missing_tags", lambda t: t.pop("tags")),
            ("missing_category", lambda t: t.pop("category")),
            ("none_tags", lambda t: t.__setitem__("tags", None)),
            ("none_category", lambda t: t.__setitem__("category", None)),
            ("list_tags", lambda t: t.__setitem__("tags", ["keep"])),
            ("int_category", lambda t: t.__setitem__("category", 123)),
            ("bool_progress", lambda t: t.__setitem__("progress", True)),
            ("str_ratio", lambda t: t.__setitem__("ratio", "2.0")),
            ("missing_save_path", lambda t: t.pop("save_path")),
            ("bad_file_entry", lambda t: t.__setitem__("files", [{"name": "", "size": 10}])),
        ]
        for label, mutate in invalid_mutations:
            with self.subTest(case=label):
                saved = copy.deepcopy(self.f.ts[0])
                try:
                    mutate(self.f.ts[0])
                    with self.assertRaises(engine.Block):
                        run(self.f.backend(), True)
                    self.assertEqual(self.f.posts, [])
                    self.assertTrue(pin.exists())
                    self.assertTrue(self.f.source.is_symlink())
                    self.assertEqual(engine.read(guard)["status"], "ready")
                    self.assertEqual(engine.sig(self.f.target), before_media)
                finally:
                    self.f.ts[0] = saved

        # Partial metadata arriving after stop must fail closed before /delete.
        self.f.on_stop = lambda: self.f.ts[0].pop("tags")
        with self.assertRaisesRegex(engine.Block, "TORRENT_METADATA_INVALID"):
            run(self.f.backend(), True)
        self.assertFalse(any(p.endswith("/delete") for p, _ in self.f.posts))
        self.assertTrue(pin.exists())
        self.assertEqual(engine.sig(self.f.target), before_media)

    def test_crash_at_archive_and_commit_boundaries_resumes_idempotently(self):
        pin, guard = self.f.pin()
        before_media = engine.sig(self.f.target)
        original_durable = engine.durable

        def crash_on_archive(path, data):
            if Path(path).parent.name == "transactions":
                raise RuntimeError("synthetic-crash-before-archive")
            original_durable(path, data)

        engine.durable = crash_on_archive
        try:
            with self.assertRaises(RuntimeError):
                run(self.f.backend(), True)
        finally:
            engine.durable = original_durable

        jp = Path(self.f.config["state"]) / "cleaner/transaction.json"
        tx = engine.read(jp)
        self.assertEqual(tx["phase"], "torrents_removed")
        archive = Path(self.f.config["state"]) / "cleaner/transactions" / f"{tx['id']}.json"
        self.assertFalse(archive.exists())

        # Simulate crash after archive write but before transaction.json phase=done commit.
        original_durable(archive, dict(tx, phase="done"))
        resumed = run(self.f.backend(), "resume")
        self.assertEqual(resumed["mode"], "completed")
        self.assertEqual(engine.read(jp)["phase"], "done")
        self.assertEqual(engine.read(archive)["phase"], "done")
        self.assertEqual(engine.sig(self.f.target), before_media)


if __name__ == "__main__":
    unittest.main()
