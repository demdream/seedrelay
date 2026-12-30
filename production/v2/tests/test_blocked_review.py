"""V2's *executed* Cleaner queue gate, not the legacy host Cleaner."""

import copy
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import engine  # noqa: E402
from blocked_review import check_queue, check_queue_for_resume  # noqa: E402
from cleaning import run  # noqa: E402
from test_v2 import HASH, Fixture  # noqa: E402

BLOCKED_HASH = HASH
SECOND_HASH = "c" * 40


class ReviewedBlockedV2(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="v2-reviewed-blocked-")
        self.addCleanup(self.temp.cleanup)
        self.f = Fixture(self.temp.name)
        self.addCleanup(self.f.close)
        self.state = Path(self.f.config["state"])
        self.queue = self.state / "queue"
        self.ledger = self.state / "cleaner/reviewed-blocked-jobs.json"
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.job_id = "d" * 64
        self.tx_id = "e" * 64
        self.event_data = (
            f"sonarr_download_id={BLOCKED_HASH.upper()}\n"
            "sonarr_eventtype=Download\n"
            "sonarr_series_id=11\n"
        ).encode("ascii")
        self.event_name = "sonarr-" + hashlib.sha256(self.event_data).hexdigest() + ".import"
        (self.queue / "events" / self.event_name).write_bytes(self.event_data)
        self.job = {
            "id": self.job_id,
            "app": "sonarr",
            "state": "BLOCKED",
            "reason": "ARR_HTTP_404",
            "txId": self.tx_id,
            "attempts": 1,
            "completed": [],
            "events": [self.event_name],
            "batch": [self.event_name],
        }
        self.job_file = self.queue / "jobs" / (self.job_id + ".json")
        self.job_file.write_text(json.dumps(self.job))
        self.f.config["cleaner"]["keep_hashes"] = [BLOCKED_HASH]
        self.write_review()

    def write_review(self):
        digest = hashlib.sha256(self.job_file.read_bytes()).hexdigest()
        self.ledger.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "jobs": {self.job_id: {"sha256": digest, "hashes": [BLOCKED_HASH]}},
                }
            )
        )

    def test_exact_reviewer_and_excluded_hash_passes(self):
        check_queue(self.f.config)
        self.assertEqual(json.loads(self.job_file.read_text())["state"], "BLOCKED")

    def test_missing_review_refuses_cleaner(self):
        self.ledger.unlink()
        with self.assertRaisesRegex(engine.Block, "PIM_BLOCKED_UNREVIEWED"):
            check_queue(self.f.config)

    def test_unprotected_hash_refuses_cleaner(self):
        self.f.config["cleaner"]["keep_hashes"] = []
        with self.assertRaisesRegex(engine.Block, "PIM_BLOCKED_UNPROTECTED"):
            check_queue(self.f.config)

    def test_job_change_requires_new_review(self):
        for reason in ("UNKNOWN", "MULTIPLE_SOURCE_DIRECTORIES"):
            with self.subTest(reason=reason):
                self.job["reason"] = reason
                self.job_file.write_text(json.dumps(self.job))
                with self.assertRaises(engine.Block):
                    check_queue(self.f.config)

    def test_event_change_refuses_cleaner(self):
        p = self.queue / "events" / self.event_name
        p.write_bytes(p.read_bytes() + b"tampered")
        with self.assertRaisesRegex(engine.Block, "PIM_BLOCKED_EVENT_CHANGED"):
            check_queue(self.f.config)

    def test_replaced_event_or_wrong_batch_refuses_cleaner(self):
        self.job["batch"] = []
        self.job_file.write_text(json.dumps(self.job))
        self.write_review()
        with self.assertRaisesRegex(engine.Block, "PIM_BLOCKED_EVIDENCE"):
            check_queue(self.f.config)

    def test_partial_job_refuses_cleaner(self):
        self.job["completed"] = [self.event_name]
        self.job_file.write_text(json.dumps(self.job))
        self.write_review()
        with self.assertRaisesRegex(engine.Block, "PIM_BLOCKED_PARTIAL"):
            check_queue(self.f.config)

    def test_both_transaction_locations_fail_closed(self):
        for directory in ("transactions", "transactions-v2", "batches", "pin-migrations"):
            with self.subTest(directory=directory):
                folder = self.state / "pim/sonarr/state" / directory
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / ("v34-" + self.tx_id + ".json")
                path.write_text(json.dumps({"phase": "done"}))
                with self.assertRaisesRegex(engine.Block, "PIM_BLOCKED_HAS_TX"):
                    check_queue(self.f.config)
                path.unlink()

    def test_open_unrelated_transaction_blocks(self):
        folder = self.state / "pim/radarr/state/transactions"
        folder.mkdir(parents=True, exist_ok=True)
        file = folder / ("v34-" + "f" * 64 + ".json")
        file.write_text(json.dumps({"phase": "prepared"}))
        with self.assertRaisesRegex(engine.Block, "PIM_TRANSACTION_OPEN"):
            check_queue(self.f.config)

    def test_pending_job_or_new_event_blocks(self):
        other = self.queue / "jobs" / ("f" * 64 + ".json")
        other.write_text(json.dumps({"id": "f" * 64, "state": "PENDING", "events": []}))
        with self.assertRaisesRegex(engine.Block, "PIM_QUEUE_NOT_DRAINED"):
            check_queue(self.f.config)
        other.unlink()
        (self.queue / "events" / ("sonarr-" + "0" * 64 + ".import")).write_bytes(b"")
        with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
            check_queue(self.f.config)

    def test_ledger_symlink_or_malformed_json_is_rejected(self):
        self.ledger.unlink()
        target = self.state / "outside-ledger.json"
        target.write_text("{}")
        self.ledger.symlink_to(target)
        with self.assertRaisesRegex(engine.Block, "PIM_REVIEW_SCHEMA"):
            check_queue(self.f.config)
        self.ledger.unlink()
        self.ledger.write_text("{")
        with self.assertRaisesRegex(engine.Block, "PIM_REVIEW_SCHEMA"):
            check_queue(self.f.config)

    def add_second_eligible_torrent(self):
        # Original torrent is protected; only this second independent
        # synthetic movie and its own torrent may be removed.
        second = self.f.media / "second.mkv"
        second.write_bytes(b"synthetic-independent-movie")
        download = self.f.download / "second.mkv"
        pin = self.f.pins / (".pim-seed-" + "a" * 24 + ".keep")
        os.link(second, pin)
        download.symlink_to(pin)
        torrent = copy.deepcopy(self.f.ts[0])
        torrent["hash"] = SECOND_HASH
        torrent["files"][0]["name"] = "second.mkv"
        torrent["files"][0]["size"] = second.stat().st_size
        self.f.ts.append(torrent)
        self.f.movies.append(
            {
                "id": 2,
                "path": "/movies",
                "hasFile": True,
                "movieFile": {
                    "id": 11,
                    "path": "/movies/second.mkv",
                    "relativePath": "second.mkv",
                    "size": second.stat().st_size,
                },
            }
        )
        identity = {
            key: str(value)
            for key, value in zip(
                ("device", "inode", "size", "mtimeNs"), engine.sig(pin), strict=True
            )
        }
        guard = {
            "id": "a" * 24,
            "pin": str(pin),
            "nativePin": str(pin),
            "identity": identity,
            "nativeIdentity": ":".join(map(str, engine.sig(pin))),
            "status": "ready",
            "storageVersion": 2,
            "app": "radarr",
            "entityId": 2,
            "fileId": 11,
            "hashes": [SECOND_HASH],
        }
        engine.durable(self.state / "pim/radarr/state/guards" / ("a" * 24 + ".json"), guard)
        return second, pin

    def test_job_changed_after_torrent_stop_prevents_any_delete(self):
        """Revalidation must re-read blocked evidence after the API stop."""
        original_pin, _ = self.f.pin()
        second, second_pin = self.add_second_eligible_torrent()

        def tamper_during_stop():
            self.job["reason"] = "MULTIPLE_SOURCE_DIRECTORIES"
            self.job_file.write_text(json.dumps(self.job))

        self.f.on_stop = tamper_during_stop
        with self.assertRaisesRegex(engine.Block, "PIM_BLOCKED_CHANGED"):
            run(self.f.backend(), True, exclusion=self.f.exclusion)
        self.assertFalse(any(endpoint.endswith("/delete") for endpoint, _ in self.f.posts))
        self.assertEqual({t["hash"] for t in self.f.ts}, {HASH, SECOND_HASH})
        self.assertTrue(original_pin.is_file())
        self.assertTrue(second_pin.is_file())
        self.assertTrue(second.is_file())
        self.assertEqual(json.loads(self.job_file.read_text())["state"], "BLOCKED")

    def test_new_import_after_torrent_stop_prevents_any_delete(self):
        self.f.pin()
        self.add_second_eligible_torrent()

        def new_import_during_stop():
            (self.queue / "events" / ("sonarr-" + "0" * 64 + ".import")).write_bytes(b"new-import")

        self.f.on_stop = new_import_during_stop
        with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
            run(self.f.backend(), True, exclusion=self.f.exclusion)
        self.assertFalse(any(endpoint.endswith("/delete") for endpoint, _ in self.f.posts))
        self.assertEqual({t["hash"] for t in self.f.ts}, {HASH, SECOND_HASH})

    def test_real_cleaner_deletes_only_eligible_torrent_with_blocked_review(self):
        original_pin = self.f.pin()
        # pin() has already been called; helper prepares a separate group.
        second, second_pin = self.add_second_eligible_torrent()
        report = run(self.f.backend(), False)
        self.assertEqual(report["selected"], 1, report)
        self.assertEqual(self.f.posts, [])
        result = run(self.f.backend(), True, exclusion=self.f.exclusion)
        self.assertEqual(result["mode"], "completed")
        self.assertEqual(result["removed_torrents"], 1)
        self.assertEqual([t["hash"] for t in self.f.ts], [HASH])
        self.assertTrue(original_pin[0].exists())
        self.assertFalse(second_pin.exists())
        self.assertTrue(second.exists())
        self.assertEqual(json.loads(self.job_file.read_text())["state"], "BLOCKED")

    def _write_canonical_import(self, app, fields):
        body = "".join(f"{k}={fields[k]}\n" for k in sorted(fields)).encode("utf-8")
        name = f"{app}-{hashlib.sha256(body).hexdigest()}.import"
        path = self.queue / "events" / name
        path.write_bytes(body)
        return path

    def test_resume_rejects_empty_incomplete_or_invalid_paths_in_import_event(self):
        from unittest.mock import patch

        journal = {
            "id": "tx-resume-paths",
            "groups": [
                {
                    "hashes": ["1" * 40],
                    "nodes": [
                        {
                            "hashes": ["1" * 40],
                            "aliases": [{"path": str(self.f.target), "role": "media"}],
                            "links": [{"path": str(self.f.source)}],
                            "media": [
                                {
                                    "app": "radarr",
                                    "entity": 1,
                                    "file": 10,
                                    "native": str(self.f.target),
                                    "path": str(self.f.target),
                                }
                            ],
                            "guards": [],
                        }
                    ],
                }
            ],
        }
        cases = [
            (
                "both_paths_empty",
                {
                    "radarr_eventtype": "Download",
                    "radarr_movie_id": "123",
                    "radarr_moviefile_id": "456",
                    "radarr_moviefile_path": "",
                    "radarr_moviefile_sourcepath": "",
                    "radarr_download_id": "2" * 40,
                },
            ),
            (
                "missing_sourcepath",
                {
                    "radarr_eventtype": "Download",
                    "radarr_movie_id": "123",
                    "radarr_moviefile_id": "456",
                    "radarr_moviefile_path": "/movies/Other/Other.mkv",
                    "radarr_download_id": "2" * 40,
                },
            ),
            (
                "missing_media_path",
                {
                    "radarr_eventtype": "Download",
                    "radarr_movie_id": "123",
                    "radarr_moviefile_id": "456",
                    "radarr_moviefile_sourcepath": "/downloads/Other.mkv",
                    "radarr_download_id": "2" * 40,
                },
            ),
            (
                "root_only_path",
                {
                    "radarr_eventtype": "Download",
                    "radarr_movie_id": "123",
                    "radarr_moviefile_id": "456",
                    "radarr_moviefile_path": "/",
                    "radarr_moviefile_sourcepath": "/downloads/Other.mkv",
                    "radarr_download_id": "2" * 40,
                },
            ),
        ]
        for label, fields in cases:
            with self.subTest(case=label):
                event_file = self._write_canonical_import("radarr", fields)
                try:
                    with patch(
                        "blocked_review._scan_queue",
                        return_value={
                            "queue": self.queue,
                            "pending_jobs": [],
                            "running_jobs": [],
                            "unowned_events": [event_file],
                        },
                    ):
                        with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
                            check_queue_for_resume(self.f.config, journal, pending_disk_work=True)
                    self.assertTrue(event_file.is_file())
                finally:
                    event_file.unlink(missing_ok=True)

    def test_resume_sonarr_identity_distinguishes_series_and_episode_ids(self):
        from unittest.mock import patch

        journal = {
            "id": "tx-sonarr-ids",
            "groups": [
                {
                    "hashes": ["1" * 40],
                    "nodes": [
                        {
                            "hashes": ["1" * 40],
                            "aliases": [{"path": "/disk/TV/ShowA/S01E01.mkv", "role": "media"}],
                            "links": [{"path": "/disk/Downloads/ShowA.S01E01.mkv"}],
                            "media": [
                                {
                                    "app": "sonarr",
                                    "entity": 42,  # episodeId
                                    "file": 100,
                                    "native": "/disk/TV/ShowA/S01E01.mkv",
                                    "path": "/disk/TV/ShowA/S01E01.mkv",
                                }
                            ],
                            "guards": [
                                {
                                    "path": "/state/pim/sonarr/state/guards/g.json",
                                    "hash": "a" * 64,
                                    "data": {
                                        "app": "sonarr",
                                        "entityId": 10,  # seriesId
                                        "episodeIds": [42],
                                        "fileId": 100,
                                        "hashes": ["1" * 40],
                                        "pin": "/disk/Pins/tv/.pim-seed-1.keep",
                                        "nativePin": "/disk/Pins/tv/.pim-seed-1.keep",
                                    },
                                }
                            ],
                        }
                    ],
                }
            ],
        }

        def run_check(fields):
            event_file = self._write_canonical_import("sonarr", fields)
            try:
                with patch(
                    "blocked_review._scan_queue",
                    return_value={
                        "queue": self.queue,
                        "pending_jobs": [],
                        "running_jobs": [],
                        "unowned_events": [event_file],
                    },
                ):
                    check_queue_for_resume(self.f.config, journal, pending_disk_work=True)
                self.assertTrue(event_file.is_file())
            finally:
                event_file.unlink(missing_ok=True)

        base = {
            "sonarr_eventtype": "Download",
            "sonarr_series_id": "99",
            "sonarr_series_title": "Other",
            "sonarr_episodefile_id": "200",
            "sonarr_episodefile_path": "/tv/Other/S01E01.mkv",
            "sonarr_episodefile_sourcepath": "/downloads/Other.S01E01.mkv",
            "sonarr_episodefile_episodeids": "500",
            "sonarr_download_id": "2" * 40,
            "sonarr_isupgrade": "False",
        }
        # Same episodeId=42 even with different series_id=99 -> MUST block.
        with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
            run_check({**base, "sonarr_episodefile_episodeids": "500,42"})
        # Same series_id=10 even with different episodeId=500 -> MUST block.
        with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
            run_check({**base, "sonarr_series_id": "10"})
        # Same episodefile_id=100 -> MUST block.
        with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
            run_check({**base, "sonarr_episodefile_id": "100"})
        # Missing or empty episodefile_episodeids / episodefile_id -> MUST block.
        with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
            run_check({**base, "sonarr_episodefile_episodeids": ""})
        with self.assertRaisesRegex(engine.Block, "PIM_IMPORT_PENDING"):
            run_check({**base, "sonarr_episodefile_id": ""})
        # Numerically equal series_id=42 != episodeId=42 when disjoint -> MUST pass.
        run_check({**base, "sonarr_series_id": "42", "sonarr_episodefile_episodeids": "500"})


if __name__ == "__main__":
    unittest.main()
