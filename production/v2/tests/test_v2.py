import copy
import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import Backend, engine
from cleaning import ExternalExclusionContract, run
from configuration import Block, load
from service import due, lock, prepare, tick

ROOT = Path(__file__).resolve().parents[3]
HASH = "a" * 40


class SyntheticTestExclusion(ExternalExclusionContract):
    """Test-only verifier: synthetic in-process HTTP server and temp directory."""

    def __init__(self):
        self.stages = []

    def assert_exclusive(self, stage):
        self.stages.append(stage)
        return True


class Fixture:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.posts = []
        self.drop_delete = False
        self.on_stop = None
        self.checking = False
        self.config = json.loads((ROOT / "production/v2/config.example.json").read_text())
        c = self.config
        c["state"] = str(self.root / "state")
        c["native_roots"] = [str(self.root / "disk")]
        self.download = self.root / "disk/Downloads"
        self.media = self.root / "disk/Movies"
        self.tv = self.root / "disk/TV"
        self.pins = self.root / "disk/Pins/movies"
        self.tvpins = self.root / "disk/Pins/tv"
        for p in (self.download, self.media, self.tv, self.pins, self.tvpins):
            p.mkdir(parents=True)
        c["pins"]["downloadsRoot"] = str(self.download)
        c["pins"]["downloadBackends"] = [str(self.download)]
        c["pins"]["mediaRoots"] = [str(self.media), str(self.tv)]
        c["pins"]["stores"] = [
            {
                "mediaRoot": str(m),
                "root": str(p),
                "backends": [{"mediaRoot": str(m), "pinRoot": str(p)}],
            }
            for m, p in ((self.media, self.pins), (self.tv, self.tvpins))
        ]
        c["mappings"] = {
            "qbittorrent": [[str(x), str(x)] for x in (self.download, self.pins, self.tvpins)],
            "radarr": [["/movies", str(self.media)]],
            "sonarr": [["/tv", str(self.tv)]],
        }
        c["cleaner"].update(enabled=True, dry_run=False)
        self.target = self.media / "movie.mkv"
        self.target.write_bytes(b"synthetic-media-content")
        self.source = self.download / "movie.mkv"
        self.source.write_bytes(self.target.read_bytes())
        self.ts = [
            {
                "hash": HASH,
                "name": "synthetic",
                "save_path": str(self.download),
                "state": "stalledUP",
                "progress": 1,
                "ratio": 1.5,
                "seeding_time": 31 * 86400,
                "upspeed": 0,
                "force_start": False,
                "category": "movies",
                "auto_tmm": True,
                "amount_left": 0,
                "content_path": str(self.source),
                "tags": "",
                "files": [
                    {
                        "index": 0,
                        "name": "movie.mkv",
                        "size": self.target.stat().st_size,
                        "priority": 1,
                        "progress": 1,
                    }
                ],
            }
        ]
        f = {
            "id": 10,
            "path": "/movies/movie.mkv",
            "relativePath": "movie.mkv",
            "size": self.target.stat().st_size,
        }
        self.movies = [{"id": 1, "path": "/movies", "hasFile": True, "movieFile": f}]
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def send(self, value, status=200):
                raw = value if isinstance(value, bytes) else json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Set-Cookie", "SID=synthetic; Path=/")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                p = urlsplit(self.path)
                q = parse_qs(p.query)
                path = p.path
                if path.endswith("/torrents/info"):
                    hashes = q.get("hashes", [""])[0].split("|")
                    self.send([t for t in fixture.ts if not hashes[0] or t["hash"] in hashes])
                    if fixture.checking:
                        fixture.checking = False
                        for t in fixture.ts:
                            t["state"] = "stoppedUP"
                    return
                if path.endswith("/torrents/export"):
                    self.send(b"d8:announce13:http://test/e")
                    return
                if path.endswith("/app/version"):
                    self.send(b"5.0.0")
                    return
                if path.endswith("/torrents/categories"):
                    self.send(
                        {
                            "movies": {"savePath": str(fixture.download)},
                            "pim-movies-seeding": {"savePath": str(fixture.download)},
                        }
                    )
                    return
                if path.endswith("/movie"):
                    self.send(fixture.movies)
                    return
                if "/movie/" in path:
                    movie_id = path.rsplit("/", 1)[-1]
                    movie = next(
                        (m for m in fixture.movies if str(m["id"]) == movie_id),
                        fixture.movies[0],
                    )
                    self.send(movie)
                    return
                if path.endswith("/series"):
                    self.send([])
                    return
                self.send({}, 404)

            def do_POST(self):
                data = parse_qs(
                    self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
                )
                path = urlsplit(self.path).path
                if path.endswith("/auth/login"):
                    self.send(b"Ok.")
                    return
                fixture.posts.append((path, data))
                if path.endswith("/stop"):
                    for t in fixture.ts:
                        t["state"] = "stoppedUP"
                        t["upspeed"] = 0
                    if fixture.on_stop:
                        fixture.on_stop()
                elif path.endswith("/start"):
                    for t in fixture.ts:
                        t["state"] = "stalledUP"
                elif path.endswith("/delete"):
                    if data.get("deleteFiles") != ["false"]:
                        self.send({}, 400)
                        return
                    fixture.ts = [t for t in fixture.ts if t["hash"] not in data["hashes"]]
                    if fixture.drop_delete:
                        self.connection.shutdown(2)
                        self.connection.close()
                        return
                elif path.endswith("/recheck"):
                    fixture.checking = True
                    for t in fixture.ts:
                        t["state"] = "checkingUP"
                elif path.endswith("/setForceStart"):
                    pass
                elif path.endswith("/setAutoManagement"):
                    for t in fixture.ts:
                        if t["hash"] in data.get("hashes", []):
                            t["auto_tmm"] = data.get("enable") == ["true"]
                elif path.endswith("/setCategory"):
                    for t in fixture.ts:
                        if t["hash"] in data.get("hashes", []):
                            if t["auto_tmm"]:
                                self.send({}, 400)
                                return
                            t["category"] = data["category"][0]
                else:
                    self.send({}, 404)
                    return
                self.send(b"")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        base = "http://127.0.0.1:" + str(self.server.server_port)
        key = self.root / "secret"
        key.write_text("synthetic-password")
        for conn in [c["qbit"], *c["arr"].values()]:
            conn["base"] = base
            conn["secretFile"] = str(key)
        self.filename = self.root / "config.json"
        self.exclusion = SyntheticTestExclusion()
        self.save()
        prepare(self.config)

    def save(self):
        self.filename.write_text(json.dumps(self.config))

    def backend(self):
        return Backend(self.config)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def pin(self):
        p = self.pins / (".pim-seed-" + "b" * 24 + ".keep")
        os.link(self.target, p)
        self.source.unlink()
        self.source.symlink_to(p)
        identity = {
            k: str(v)
            for k, v in zip(("device", "inode", "size", "mtimeNs"), engine.sig(p), strict=True)
        }
        g = {
            "id": "b" * 24,
            "pin": str(p),
            "nativePin": str(p),
            "identity": identity,
            "nativeIdentity": ":".join(map(str, engine.sig(p))),
            "status": "ready",
            "storageVersion": 2,
            "app": "radarr",
            "entityId": 1,
            "fileId": 10,
            "hashes": [HASH],
        }
        gp = Path(self.config["state"]) / "pim/radarr/state/guards" / ("b" * 24 + ".json")
        engine.durable(gp, g)
        return p, gp


class Integration(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.f = Fixture(self.temp.name)

    def tearDown(self):
        self.f.close()
        self.temp.cleanup()

    def test_current_dry_run_does_not_post(self):
        self.f.pin()
        report = run(self.f.backend(), False)
        self.assertEqual(report["selected"], 1)
        self.assertEqual(self.f.posts, [])

    def test_historical_adjacent_pin_is_resolved_but_never_assumed_disposable(self):
        isolated, guard = self.f.pin()
        adjacent = self.f.media / (".pim-seed-" + "d" * 24 + ".keep")
        os.link(isolated, adjacent)
        cross = self.f.download / "cross.mkv"
        cross.symlink_to(adjacent)
        extra = copy.deepcopy(self.f.ts[0])
        extra.update(hash="c" * 40, ratio=0.5)
        extra["files"][0]["name"] = cross.name
        self.f.ts.append(extra)
        self.f.config["mappings"]["qbittorrent"].append([str(self.f.media), str(self.f.media)])
        before = engine.sig(self.f.target)
        self.assertEqual(run(self.f.backend(), True, exclusion=self.f.exclusion)["selected"], 0)
        self.assertTrue(adjacent.exists())
        self.assertTrue(isolated.exists())
        self.assertEqual(self.f.posts, [])
        extra["ratio"] = 1.5
        report = run(self.f.backend(), True, exclusion=self.f.exclusion)
        self.assertEqual(report["selected"], 0)
        self.assertEqual(len(report["groups"]), 1)
        self.assertEqual(len(report["groups"][0]["hashes"]), 2)
        self.assertIn("UNCLASSIFIED_LIBRARY_FILE", report["groups"][0]["reasons"])
        self.assertEqual(report["errors"], [])
        self.assertEqual(engine.sig(self.f.target), before)
        self.assertTrue(adjacent.exists())
        self.assertTrue(isolated.exists())
        self.assertTrue(cross.is_symlink())
        self.assertEqual(engine.read(guard)["status"], "ready")
        self.assertEqual(self.f.posts, [])

    def test_current_cleanup_preserves_media_and_retires_guard(self):
        pin, guard = self.f.pin()
        guard.chmod(0o660)
        metadata = guard.stat()
        before = engine.sig(self.f.target)
        result = run(self.f.backend(), True, exclusion=self.f.exclusion)
        self.assertEqual(result["mode"], "completed")
        self.assertEqual(engine.sig(self.f.target), before)
        self.assertFalse(pin.exists())
        self.assertFalse(self.f.source.is_symlink())
        self.assertEqual(engine.read(guard)["status"], "retired")
        after = guard.stat()
        self.assertEqual(
            (after.st_uid, after.st_gid, after.st_mode),
            (metadata.st_uid, metadata.st_gid, metadata.st_mode),
        )
        self.assertEqual(self.f.ts, [])
        self.assertEqual(sum(p.endswith("/delete") for p, _ in self.f.posts), 1)

    def test_invalid_guard_blocks_before_any_mutation(self):
        pin, guard = self.f.pin()
        guard.chmod(0o644)
        with self.assertRaisesRegex(engine.Block, "UNSAFE_GUARD_MODE"):
            run(self.f.backend(), True, exclusion=self.f.exclusion)
        self.assertEqual(self.f.posts, [])
        self.assertTrue(pin.exists())
        self.assertTrue(self.f.source.is_symlink())
        self.assertEqual(engine.read(guard)["status"], "ready")

    def test_foreign_guard_owner_blocks_before_any_mutation(self):
        pin, guard = self.f.pin()
        guard.chmod(0o660)
        with patch.object(engine.os, "geteuid", return_value=guard.stat().st_uid + 1):
            with self.assertRaisesRegex(engine.Block, "GUARD_OWNER_UNSUPPORTED"):
                run(self.f.backend(), True, exclusion=self.f.exclusion)
        self.assertEqual(self.f.posts, [])
        self.assertTrue(pin.exists())
        self.assertTrue(self.f.source.is_symlink())

    def test_resume_after_guard_retirement(self):
        pin, guard = self.f.pin()
        original = engine.retire_guard

        def interrupted(*args):
            original(*args)
            raise RuntimeError("synthetic-power-loss-after-retire")

        engine.retire_guard = interrupted
        try:
            with self.assertRaises(RuntimeError):
                run(self.f.backend(), True, exclusion=self.f.exclusion)
        finally:
            engine.retire_guard = original
        self.assertEqual(engine.read(guard)["status"], "retired")
        run(self.f.backend(), "resume", exclusion=self.f.exclusion)
        self.assertEqual(sum(p.endswith("/delete") for p, _ in self.f.posts), 1)
        self.assertTrue(self.f.target.exists())
        self.assertFalse(pin.exists())

    def test_lost_delete_response_reconciles_without_second_post(self):
        self.f.pin()
        self.f.drop_delete = True
        run(self.f.backend(), True, exclusion=self.f.exclusion)
        self.assertEqual(sum(p.endswith("/delete") for p, _ in self.f.posts), 1)

    def test_external_cross_seed_after_stop_blocks_delete(self):
        self.f.pin()

        def addition():
            extra = copy.deepcopy(self.f.ts[0])
            extra["hash"] = "c" * 40
            self.f.ts.append(extra)

        self.f.on_stop = addition
        with self.assertRaisesRegex(engine.Block, "QBIT_STRUCTURE_CHANGED"):
            run(self.f.backend(), True, exclusion=self.f.exclusion)
        self.assertFalse(any(p.endswith("/delete") for p, _ in self.f.posts))
        self.assertTrue(self.f.source.exists())

    def test_external_arr_replacement_blocks_delete(self):
        self.f.pin()
        self.f.on_stop = lambda: self.f.movies[0]["movieFile"].update(id=11)
        with self.assertRaisesRegex(engine.Block, "ARR_CHANGED"):
            run(self.f.backend(), True, exclusion=self.f.exclusion)
        self.assertFalse(any(p.endswith("/delete") for p, _ in self.f.posts))

    def test_cross_seed_threshold_is_group_wide(self):
        self.f.pin()
        t = copy.deepcopy(self.f.ts[0])
        t["hash"] = "c" * 40
        t["ratio"] = 0.5
        self.f.ts.append(t)
        self.assertEqual(run(self.f.backend(), False)["selected"], 0)

    def test_library_symlink_is_never_cleanup_authority(self):
        pin, _ = self.f.pin()
        (self.f.media / "useful-link.mkv").symlink_to(pin)
        self.assertEqual(run(self.f.backend(), False)["selected"], 0)

    def test_unknown_hardlink_blocks(self):
        pin, _ = self.f.pin()
        os.link(pin, self.f.root / "unknown-alias")
        self.assertEqual(run(self.f.backend(), False)["selected"], 0)

    def test_map_ambiguity_and_unaccepted_contract(self):
        self.f.config["mappings"]["radarr"].append(["/movies", str(self.f.tv)])
        self.f.save()
        with self.assertRaisesRegex(Block, "AMBIGUOUS"):
            load(self.f.filename)
        self.f.config["mappings"]["radarr"].pop()
        self.f.config["mount_contract"]["arrCannotAccessPinDirectories"] = False
        self.f.save()
        with self.assertRaisesRegex(Block, "MOUNT_CONTRACT"):
            load(self.f.filename)

    def test_interrupted_unlink_resumes_without_repeating_delete(self):
        pin, guard = self.f.pin()
        original = engine.unlink_safe
        count = 0

        def interrupted(p, s, missing_allowed=False):
            nonlocal count
            value = original(p, s, missing_allowed)
            count += 1
            if count == 1:
                raise RuntimeError("synthetic-power-loss-after-unlink")
            return value

        engine.unlink_safe = interrupted
        try:
            with self.assertRaises(RuntimeError):
                run(self.f.backend(), True, exclusion=self.f.exclusion)
        finally:
            engine.unlink_safe = original
        self.assertEqual(
            engine.read(self.f.backend().state / "transaction.json")["phase"], "torrents_removed"
        )
        run(self.f.backend(), "resume", exclusion=self.f.exclusion)
        self.assertEqual(sum(p.endswith("/delete") for p, _ in self.f.posts), 1)
        self.assertTrue(self.f.target.exists())
        self.assertFalse(pin.exists())

    def test_real_pim_engine_then_cleaner_over_http(self):
        self.f.config["pim_enabled"] = True
        self.f.save()
        prepare(self.f.config)
        raw = (
            "radarr_eventtype=Download\nradarr_movie_id=1\nradarr_moviefile_id=10\nradarr_moviefile_path=/movies/movie.mkv\nradarr_moviefile_sourcepath=/downloads/movie.mkv\nradarr_download_id="
            + HASH
            + "\n"
        ).encode()
        queue = Path(self.f.config["state"]) / "queue/events"
        (queue / ("radarr-" + hashlib.sha256(raw).hexdigest() + ".import")).write_bytes(raw)
        with lock(self.f.config["state"]) as fd:
            result = tick(self.f.config, self.f.filename, fd)
        self.assertEqual(result["status"], "DONE", result)
        self.assertTrue(self.f.source.is_symlink())
        self.assertEqual(self.f.target.stat().st_nlink, 2)
        self.assertEqual(self.f.source.read_bytes(), self.f.target.read_bytes())
        run(self.f.backend(), True, exclusion=self.f.exclusion)
        self.assertTrue(self.f.target.is_file())
        self.assertFalse(self.f.source.exists())

    def test_post_import_category_retirement_in_real_v2_tick(self):
        """V2 policy reaches actual Node PIM child through environment and API."""
        self.f.config["pim_enabled"] = True
        self.f.save()
        prepare(self.f.config)
        policy = {
            "schema": 1,
            "enabled": True,
            "rules": {
                "radarr": {
                    "source": "movies",
                    "target": "pim-movies-seeding",
                    "savePath": str(self.f.download),
                }
            },
        }
        policy_path = self.f.root / "post-import-categories.json"
        policy_path.write_text(json.dumps(policy))
        raw = (
            "radarr_eventtype=Download\nradarr_movie_id=1\nradarr_moviefile_id=10\n"
            "radarr_moviefile_path=/movies/movie.mkv\n"
            "radarr_moviefile_sourcepath=/downloads/movie.mkv\nradarr_download_id=" + HASH + "\n"
        ).encode()
        queue = Path(self.f.config["state"]) / "queue/events"
        (queue / ("radarr-" + hashlib.sha256(raw).hexdigest() + ".import")).write_bytes(raw)
        with patch.dict(os.environ, {"PIM_POST_IMPORT_CATEGORIES_FILE": str(policy_path)}):
            with lock(self.f.config["state"]) as fd:
                result = tick(self.f.config, self.f.filename, fd)
        self.assertEqual(result["status"], "DONE", result)
        self.assertEqual(result.get("category", {}).get("status"), "APPLIED", result)
        self.assertEqual(self.f.ts[0]["category"], "pim-movies-seeding")
        self.assertFalse(self.f.ts[0]["auto_tmm"])
        self.assertTrue(self.f.source.is_symlink())
        self.assertEqual(self.f.source.read_bytes(), self.f.target.read_bytes())
        self.assertEqual(
            [
                endpoint.rsplit("/", 1)[-1]
                for endpoint, _ in self.f.posts
                if endpoint.endswith(("/setAutoManagement", "/setCategory"))
            ],
            ["setAutoManagement", "setCategory"],
        )
        self.assertEqual(self.f.ts[0]["save_path"], str(self.f.download))

    def test_replaced_pin_is_removed_but_new_media_is_preserved(self):
        pin, guard = self.f.pin()
        self.f.target.unlink()
        self.f.target.write_bytes(b"new-current-release")
        self.f.movies[0]["movieFile"].update(id=11, size=self.f.target.stat().st_size)
        before = engine.sig(self.f.target)
        run(self.f.backend(), True, exclusion=self.f.exclusion)
        self.assertEqual(engine.sig(self.f.target), before)
        self.assertFalse(pin.exists())
        self.assertEqual(engine.read(guard)["status"], "retired")

    def test_proven_ordinary_orphan_and_multifile_unknown(self):
        self.f.ts = []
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
        run(self.f.backend(), True, exclusion=self.f.exclusion)
        self.assertFalse(self.f.source.exists())
        self.assertTrue(self.f.target.exists())
        self.assertEqual(self.f.posts, [])

    def test_multifile_group_with_unproven_file_is_not_partially_cleaned(self):
        self.f.pin()
        unknown = self.f.download / "unknown.bin"
        unknown.write_bytes(b"unknown")
        self.f.ts[0]["files"].append(
            {"name": "unknown.bin", "size": 7, "priority": 1, "progress": 1, "index": 1}
        )
        self.assertEqual(run(self.f.backend(), True, exclusion=self.f.exclusion)["selected"], 0)
        self.assertEqual(self.f.posts, [])
        self.assertTrue(unknown.exists())

    def test_resume_without_pending_journal_never_starts_a_new_cleanup(self):
        self.f.pin()
        with self.assertRaisesRegex(engine.Block, "NO_RESUMABLE_TRANSACTION"):
            run(self.f.backend(), "resume", exclusion=self.f.exclusion)
        self.assertEqual(self.f.posts, [])

    def test_delete_files_true_is_forbidden(self):
        with self.assertRaisesRegex(engine.Block, "API_DELETE_FILES"):
            self.f.backend().q("torrents/delete", {"hashes": HASH, "deleteFiles": "true"})
        self.assertEqual(self.f.posts, [])

    def test_common_lock_rejects_second_owner(self):
        with lock(self.f.config["state"]):
            with self.assertRaises(BlockingIOError):
                with lock(self.f.config["state"]):
                    pass


class Schedule(unittest.TestCase):
    def test_dst_repeat_once_and_missing_hour_catches_up(self):
        zone = ZoneInfo("Europe/Paris")
        self.assertTrue(due(datetime(2026, 10, 25, 2, 40, tzinfo=zone, fold=0), "02:30", None))
        self.assertFalse(
            due(datetime(2026, 10, 25, 2, 40, tzinfo=zone, fold=1), "02:30", "2026-10-25")
        )
        self.assertTrue(due(datetime(2026, 3, 29, 3, 0, tzinfo=zone), "02:30", None))
        self.assertFalse(due(datetime(2026, 3, 29, 1, 59, tzinfo=zone), "02:30", None))


if __name__ == "__main__":
    unittest.main()
