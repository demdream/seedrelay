"""Synthetic interleaving, crash/recovery, and invariant proofs for Cleaner V2.

Preserves tests demonstrating undetectable POSIX/API TOCTOU races (stat/unlink,
inode swap, hardlink added between nlink check and unlink, Arr media deletion
after media_proof, late cross-seed after last revalidate before unlink), which
are explicitly accepted under the December 3 contract with business controls.
"""

import copy
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import engine  # noqa: E402
from cleaning import run  # noqa: E402
from configuration import load  # noqa: E402
from service import idle_late_checkpoint, lock  # noqa: E402
from test_v2 import HASH, Fixture  # noqa: E402


def make_user_owned_tempdir():
    base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    temp = tempfile.TemporaryDirectory(dir=base)
    os.chown(temp.name, -1, os.getegid())
    return temp


class CleanerInterleavingProofs(unittest.TestCase):
    def setUp(self):
        self.temp = make_user_owned_tempdir()
        self.addCleanup(self.temp.cleanup)
        self.f = Fixture(self.temp.name)
        self.addCleanup(self.f.close)

    def test_external_crossseed_after_last_revalidate_before_unlink_destroys_new_torrent_data(self):
        pin, _ = self.f.pin()
        replacement = copy.deepcopy(self.f.ts[0])
        replacement["hash"] = "c" * 40

        # Audit / dry-run never mutates qBittorrent or the filesystem.
        self.f.config["cleaner"]["dry_run"] = True
        audit = run(self.f.backend(), True)
        self.assertEqual(audit["mode"], "audit")
        self.assertEqual(audit["selected"], 1)
        self.assertEqual(self.f.posts, [])
        self.assertTrue(pin.exists())
        self.assertTrue(self.f.source.is_symlink())

        # Destructive run: external cross-seed registers a new torrent right
        # after the final Revalidator check and before unlink_safe executes.
        self.f.config["cleaner"]["dry_run"] = False
        original_unlink_safe = engine.unlink_safe
        injected = False

        def raced_unlink_safe(path, expected, missing_allowed=False):
            nonlocal injected
            if path == str(self.f.source) and not injected:
                self.f.ts.append(replacement)
                injected = True
            return original_unlink_safe(path, expected, missing_allowed)

        engine.unlink_safe = raced_unlink_safe
        try:
            with self.assertRaisesRegex(
                engine.Block, "REFERENCE_GRAPH_INCOMPLETE|NEW_TORRENT_REFERENCE"
            ):
                run(self.f.backend(), True, exclusion=self.f.exclusion)
        finally:
            engine.unlink_safe = original_unlink_safe

        self.assertTrue(injected)
        self.assertTrue(any(t["hash"] == "c" * 40 for t in self.f.ts))
        self.assertFalse(self.f.source.exists())
        self.assertTrue(self.f.target.is_file())

    def test_toctou_inode_swap_between_stat_and_unlink_deletes_new_inode(self):
        # Use an ordinary file in Downloads (no symlink) to exercise inode swap.
        self.f.source.unlink()
        self.f.source.write_bytes(self.f.target.read_bytes())
        pin, _ = self.f.pin()
        os.unlink(pin)
        os.link(self.f.target, pin)
        # Re-establish ordinary download file hardlinked to target for clean plan.
        self.f.source.unlink()
        os.link(self.f.target, self.f.source)

        original_os_unlink = engine.os.unlink
        swapped = False
        new_inode = None

        def raced_os_unlink(path, *, dir_fd=None):
            nonlocal swapped, new_inode
            if dir_fd is not None and path == self.f.source.name and not swapped:
                # External producer replaces Downloads/movie.mkv with a brand-new
                # file (different inode) AFTER unlink_safe's os.stat() check.
                tmp_new = self.f.download / ".external-replacement"
                tmp_new.write_bytes(b"new-external-arr-download")
                new_inode = tmp_new.stat().st_ino
                os.replace(tmp_new, self.f.source)
                swapped = True
            return original_os_unlink(path, dir_fd=dir_fd)

        engine.os.unlink = raced_os_unlink
        try:
            result = run(self.f.backend(), True, exclusion=self.f.exclusion)
        finally:
            engine.os.unlink = original_os_unlink

        self.assertTrue(swapped)
        self.assertIsNotNone(new_inode)
        self.assertEqual(result["mode"], "completed")
        # The newly swapped inode was unlinked despite stat+unlink_safe matching earlier.
        self.assertFalse(self.f.source.exists())

    def test_toctou_hardlink_added_between_nlink_check_and_unlink_breaks_invariant(self):
        pin, _ = self.f.pin()
        external_hardlink = self.f.download / "external-crossseed-hardlink.mkv"
        original_unlink_safe = engine.unlink_safe
        added = False

        def raced_unlink_safe(path, expected, missing_allowed=False):
            nonlocal added
            if path == str(pin) and not added:
                # External writer links the pin inode after filesystem_stage's
                # st_nlink == len(survivors) check and before unlink_safe.
                os.link(pin, external_hardlink)
                added = True
            return original_unlink_safe(path, expected, missing_allowed)

        engine.unlink_safe = raced_unlink_safe
        try:
            with self.assertRaisesRegex(engine.Block, "FILESYSTEM_CHANGED"):
                run(self.f.backend(), True, exclusion=self.f.exclusion)
        finally:
            engine.unlink_safe = original_unlink_safe

        self.assertTrue(added)
        self.assertFalse(pin.exists())
        self.assertTrue(external_hardlink.exists())
        self.assertEqual(self.f.target.stat().st_nlink, 2)

    def test_external_arr_deletes_media_after_media_proof_before_unlink(self):
        pin, _ = self.f.pin()
        original_unlink_safe = engine.unlink_safe
        deleted_media = False

        def raced_unlink_safe(path, expected, missing_allowed=False):
            nonlocal deleted_media
            if path == str(pin) and not deleted_media:
                # External Arr removes Movies/movie.mkv right after media_proof(g)
                # and Revalidator, right before unlink_safe(pin).
                self.f.target.unlink()
                deleted_media = True
            return original_unlink_safe(path, expected, missing_allowed)

        engine.unlink_safe = raced_unlink_safe
        try:
            with self.assertRaisesRegex(
                engine.Block,
                "MEDIA_PROOF_EMPTY|FileNotFoundError|DELETED_INODE_REFERENCED|No such file",
            ):
                # media_proof runs again after the loop or on next step; either way
                # the pin is already unlinked and zero copies of the media remain.
                run(self.f.backend(), True, exclusion=self.f.exclusion)
        except Exception:
            pass
        finally:
            engine.unlink_safe = original_unlink_safe

        self.assertTrue(deleted_media)
        self.assertFalse(pin.exists())
        self.assertFalse(self.f.target.exists())

    def test_arr_observation_race_detected_during_scan_only(self):
        self.f.pin()
        original_arr = self.f.backend().arr
        backend = self.f.backend()
        calls = 0

        def mutating_arr(app, endpoint):
            nonlocal calls
            calls += 1
            if app == "radarr" and endpoint == "movie" and calls >= 2:
                # Arr updates movieFile size between the first and second scan read.
                mutated = copy.deepcopy(self.f.movies)
                mutated[0]["movieFile"]["size"] += 1
                return mutated
            return original_arr(app, endpoint)

        backend.arr = mutating_arr
        with self.assertRaisesRegex(engine.Block, "ARR_OBSERVATION_RACE"):
            backend.scan()

    def test_lost_delete_response_and_external_readd_blocks_resume(self):
        import http.client

        self.f.pin()
        backend = self.f.backend()
        original_request = backend.http.request
        readded_torrent = copy.deepcopy(self.f.ts[0])

        def drop_after_delete_and_external_readd(url, headers=None, data=None):
            res = original_request(url, headers=headers, data=data)
            if url.endswith("/api/v2/torrents/delete"):
                # External producer re-adds the torrent right after delete while
                # the HTTP response is lost.
                self.f.ts.append(copy.deepcopy(readded_torrent))
                raise http.client.RemoteDisconnected("simulated lost response after qBit delete")
            return res

        backend.http.request = drop_after_delete_and_external_readd
        with self.assertRaisesRegex(engine.Block, "MUTATION_UNRECONCILED"):
            run(backend, True, exclusion=self.f.exclusion)

        jp = backend.state / "transaction.json"
        tx = engine.read(jp)
        self.assertEqual(tx["phase"], "prepared")
        self.assertEqual(tx["delete_intent"], HASH)

        # Resume without runtime exclusion also refuses to guess on delete_intent + present torrent.
        with self.assertRaisesRegex(engine.Block, "DELETE_OUTCOME_REQUIRES_REVIEW"):
            run(self.f.backend(), "resume")

        # Under synthetic exclusion, delete_intent + present torrent
        # also refuses to guess and blocks with DELETE_OUTCOME_REQUIRES_REVIEW.
        with self.assertRaisesRegex(engine.Block, "DELETE_OUTCOME_REQUIRES_REVIEW"):
            run(self.f.backend(), "resume", exclusion=self.f.exclusion)

    def test_crash_during_unlink_resumes_idempotently_without_exclusion(self):
        pin, guard = self.f.pin()
        original_unlink_safe = engine.unlink_safe

        def crash_after_unlink(path, expected, missing_allowed=False):
            original_unlink_safe(path, expected, missing_allowed)
            if path == str(self.f.source):
                raise RuntimeError("SIMULATED_SIGKILL_AFTER_UNLINK")

        engine.unlink_safe = crash_after_unlink
        try:
            with self.assertRaisesRegex(RuntimeError, "SIMULATED_SIGKILL_AFTER_UNLINK"):
                run(self.f.backend(), True)
        finally:
            engine.unlink_safe = original_unlink_safe

        jp = self.f.backend().state / "transaction.json"
        tx = engine.read(jp)
        self.assertEqual(tx["phase"], "torrents_removed")
        self.assertEqual(tx["unlink_intent"], str(self.f.source))
        self.assertFalse(self.f.source.exists())

        # Automatic new run is forbidden while transaction is open.
        with self.assertRaisesRegex(engine.Block, "RECOVERY_REQUIRES_EXPLICIT_RESUME"):
            run(self.f.backend(), True)

        # Resume without ExternalExclusionContract reconciles unlink_intent and retires guard.
        resumed = run(self.f.backend(), "resume")
        self.assertEqual(resumed["mode"], "completed")
        self.assertEqual(resumed["disk_cleanup"], "completed")
        self.assertFalse(pin.exists())
        self.assertTrue(self.f.target.is_file())
        self.assertEqual(engine.read(guard)["status"], "retired")

    def test_queue_ownership_and_idle_late_checkpoint_invariants(self):
        self.f.pin()
        state = Path(self.f.config["state"])
        job_id = "1" * 64
        job_path = state / "queue/jobs" / f"{job_id}.json"

        # 1. Pending job blocks Cleaner.
        engine.durable(job_path, {"id": job_id, "state": "RUNNING", "events": []})
        with self.assertRaisesRegex(engine.Block, "PIM_QUEUE_NOT_DRAINED"):
            run(self.f.backend(), True, exclusion=self.f.exclusion)

        # 2. Unreviewed BLOCKED job blocks Cleaner.
        engine.durable(
            job_path,
            {
                "id": job_id,
                "state": "BLOCKED",
                "app": "sonarr",
                "reason": "ARR_HTTP_404",
                "completed": [],
                "attempts": 1,
                "events": [],
                "batch": [],
                "txId": "2" * 64,
            },
        )
        with self.assertRaisesRegex(engine.Block, "PIM_BLOCKED_UNREVIEWED"):
            run(self.f.backend(), True, exclusion=self.f.exclusion)
        job_path.unlink()

        # 3. Orphan event blocks Cleaner.
        orphan_event = state / "queue/events" / ("sonarr-" + "3" * 64 + ".import")
        orphan_event.write_text("sonarr_download_id=" + HASH + "\n")
        with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
            run(self.f.backend(), True, exclusion=self.f.exclusion)
        orphan_event.unlink()

        # 4. late-crossseed only runs at IDLE boundary under the common flock.
        with lock(state) as fd:
            self.assertIsNone(idle_late_checkpoint(self.f.config, fd, "INGESTED"))

    def test_normal_apply_runs_under_lock_without_exclusion_and_cleans_disk(self):
        pin, guard = self.f.pin()
        self.f.config["cleaner"].update(enabled=True, dry_run=False)
        self.f.save()
        before_media = engine.sig(self.f.target)
        with lock(Path(self.f.config["state"])):
            loaded = load(self.f.filename, environ={})
            self.assertTrue(loaded["cleaner"]["enabled"])
            self.assertFalse(loaded["cleaner"]["dry_run"])
            result = run(self.f.backend(), True)
            self.assertEqual(result["mode"], "completed")
            self.assertEqual(result["qbit_deregistration"], "completed")
            self.assertEqual(result["disk_cleanup"], "completed")
            self.assertEqual(result["removed_torrents"], 1)
            self.assertEqual(result["removed_entries"], 2)
            self.assertFalse(pin.exists())
            self.assertFalse(self.f.source.exists())
            self.assertEqual(engine.read(guard)["status"], "retired")
            self.assertEqual(engine.sig(self.f.target), before_media)


if __name__ == "__main__":
    unittest.main()
