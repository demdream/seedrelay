"""Physical backend coverage, excluded share disks, hardlinks and fail-closed paths."""

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "production/v2"))
# Imports below require the test-only module search path above.
from backend import engine  # noqa: E402
from cleaning import run  # noqa: E402
from configuration import Block, load  # noqa: E402
from test_v2 import HASH, Fixture  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "unraid_share_audit", ROOT / "production/v2/host/unraid-share-audit.py"
)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


class TwoDiskFixture:
    def __init__(self, parent):
        self.f = Fixture(parent)
        f = self.f
        self.disk2 = f.root / "disk2"
        self.movie2 = self.disk2 / "Movies"
        self.pin2 = self.disk2 / "Pins/movies"
        for d in (self.movie2, self.pin2):
            d.mkdir(parents=True)
        self.logical_media = f.root / "virtual/Movies"
        self.logical_pins = f.root / "virtual/Pins/movies"
        self.logical_media.mkdir(parents=True)
        self.logical_pins.mkdir(parents=True)
        f.config["native_roots"].append(str(self.disk2))
        f.config["pins"]["mediaRoots"][0] = str(self.logical_media)
        s = f.config["pins"]["stores"][0]
        s["mediaRoot"] = str(self.logical_media)
        s["root"] = str(self.logical_pins)
        s["backends"].append({"mediaRoot": str(self.movie2), "pinRoot": str(self.pin2)})
        f.config["mappings"]["radarr"] = [["/movies", str(self.logical_media)]]
        f.config["mappings"]["qbittorrent"][1] = [str(self.logical_pins), str(self.logical_pins)]
        # The disk1 original file is replaced by disk2 physical media.
        f.target.unlink()
        target = self.movie2 / "movie.mkv"
        target.write_bytes(b"synthetic-media-content")
        pin = self.pin2 / (".pim-seed-" + "b" * 24 + ".keep")
        os.link(target, pin)
        (self.logical_media / target.name).symlink_to(target)
        (self.logical_pins / pin.name).symlink_to(pin)
        f.source.unlink()
        f.source.symlink_to(self.logical_pins / pin.name)
        # The synthetic logical share is a symlink: PIM records its logical
        # lstat identity separately from the actual disk inode identity.
        identity = dict(
            zip(
                ("device", "inode", "size", "mtimeNs"),
                (str(v) for v in engine.sig(self.logical_pins / pin.name)),
                strict=True,
            )
        )
        guard = {
            "id": "b" * 24,
            "pin": str(self.logical_pins / pin.name),
            "nativePin": str(pin),
            "identity": identity,
            "nativeIdentity": ":".join(map(str, engine.sig(pin))),
            "status": "ready",
            "storageVersion": 2,
            "app": "radarr",
            "entityId": 1,
            "fileId": 10,
            "hashes": [HASH],
        }
        engine.durable(
            Path(f.config["state"]) / "pim/radarr/state/guards" / (guard["id"] + ".json"), guard
        )
        self.target = target

    def close(self):
        self.f.close()


class PathCoverage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.x = TwoDiskFixture(tmp.name)
        self.addCleanup(self.x.close)

    def test_disk2_is_found_via_explicit_backend_and_inodes(self):
        x = self.x
        t = x.f.backend()
        logical = str(x.logical_media / "movie.mkv")
        self.assertEqual(t.native(logical), str(x.target))
        self.assertEqual(
            t.native(
                str(x.logical_pins / x.target.with_name(".pim-seed-" + "b" * 24 + ".keep").name)
            ),
            str(x.pin2 / (".pim-seed-" + "b" * 24 + ".keep")),
        )
        report = run(t, False)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["selected"], 1)
        self.assertIn(
            str(x.target), [m["native"] for n in report["groups"][0]["nodes"] for m in n["media"]]
        )
        self.assertEqual(x.target.stat().st_nlink, 2)  # physical media + isolated pin only

    def test_duplicate_same_relative_filename_is_rejected(self):
        x = self.x
        (x.f.media / "movie.mkv").write_bytes(x.target.read_bytes())
        with self.assertRaisesRegex(engine.Block, "NATIVE_LOCATION_MISSING_OR_DUPLICATED"):
            x.f.backend().native(str(x.logical_media / "movie.mkv"))
        report = run(x.f.backend(), False)
        self.assertEqual(report["selected"], 0)
        self.assertTrue(any(e["reason"] == "ARR_FILE_UNRESOLVED" for e in report["errors"]))

    def test_unmounted_backend_is_refused(self):
        x = self.x
        x.f.config["native_roots"].append("/storage/disk99")
        x.f.config["pins"]["stores"][0]["backends"].append(
            {"mediaRoot": "/storage/disk99/Movies", "pinRoot": "/storage/disk99/Pins"}
        )
        with self.assertRaisesRegex(engine.Block, "NATIVE_DISK_NOT_MOUNTED"):
            x.f.backend().scan_roots()

    def test_nonexistent_directory_allowed_only_on_real_mounted_parent(self):
        x = self.x
        missing = self.x.disk2 / "Downloads"
        x.f.config["pins"]["downloadBackends"].append(str(missing))
        self.assertFalse(missing.exists())
        roots = x.f.backend().scan_roots()
        self.assertNotIn((str(missing), str(x.f.download)), roots)
        self.assertIn((str(x.movie2), str(x.logical_media)), roots)

    def test_config_rejects_media_pin_across_different_disks(self):
        x = self.x
        x.f.config["pins"]["stores"][0]["backends"][1]["pinRoot"] = str(x.f.pins)
        x.f.save()
        with self.assertRaisesRegex(Block, "PIN_MEDIA_DIFFERENT_DISK"):
            load(x.f.filename)

    def test_missing_pin_checks_all_backends(self):
        x = self.x
        name = ".pim-seed-" + "c" * 24 + ".keep"
        logical = str(x.logical_pins / name)
        candidates = x.f.backend().missing_native_candidates(logical)
        self.assertEqual(len(candidates), 2)
        self.assertIn(str(x.pin2 / name), candidates)
        (x.pin2 / name).write_bytes(b"old pin still exists")
        self.assertTrue(any(os.path.lexists(p) for p in candidates))
        self.assertIsNone(x.f.backend().missing_target("/outside/unknown.keep"))
        self.assertEqual(x.f.backend().missing_native_candidates("/outside/unknown.keep"), [])


class SharePolicyAudit(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.mnt = self.root / "mnt"
        self.mnt.mkdir()
        self.shares = self.root / "shares"
        self.shares.mkdir()
        for disk in ("disk1", "disk2", "download-cache"):
            (self.mnt / disk).mkdir()
        (self.mnt / "disk2/Movies/Films").mkdir(parents=True)
        (self.mnt / "disk1/Movies/Films").mkdir(parents=True)
        (self.mnt / "download-cache/Downloads").mkdir(parents=True)
        (self.shares / "Movies.cfg").write_text(
            'shareInclude=""\nshareExclude="disk2"\nshareUseCache="no"\n'
        )
        (self.shares / "Downloads.cfg").write_text(
            'shareInclude=""\nshareExclude=""\nshareUseCache="prefer"\n'
            'shareCachePool="download-cache"\nshareCachePool2=""\n'
        )
        self.topology = {
            "native_roots": ["/storage/disk1", "/storage/disk2", "/storage/download-cache"],
            "pins": {
                "stores": [
                    {
                        "mediaRoot": "/media/movies",
                        "root": "/pim-pins/movies",
                        "backends": [
                            {
                                "mediaRoot": "/storage/disk1/Movies/Films",
                                "pinRoot": "/storage/disk1/Movies/.pim-pins",
                            }
                        ],
                    }
                ],
                "downloadBackends": [
                    "/storage/disk1/Downloads",
                    "/storage/disk2/Downloads",
                    "/storage/download-cache/Downloads",
                ],
            },
        }

    def check(self):
        return audit.check(
            self.topology,
            str(self.mnt),
            str(self.shares),
            is_mount=lambda p: Path(p).name in ("disk1", "disk2", "download-cache"),
        )

    def test_excluded_disk_with_existing_data_is_still_required(self):
        result = self.check()
        self.assertFalse(result["ok"])
        item = result["shares"]["Movies/Films"]
        self.assertEqual(item["new_allocation"], ["disk1"])
        self.assertEqual(item["existing_data"], ["disk1", "disk2"])
        self.assertEqual(item["missing"], ["disk2"])

    def test_declared_disk2_and_pins_pass_inventory(self):
        self.topology["pins"]["stores"][0]["backends"].append(
            {
                "mediaRoot": "/storage/disk2/Movies/Films",
                "pinRoot": "/storage/disk2/Movies/.pim-pins",
            }
        )
        self.assertTrue(self.check()["ok"])

    def test_missing_download_spill_disk_is_reported(self):
        self.topology["pins"]["downloadBackends"].remove("/storage/disk2/Downloads")
        result = self.check()
        self.assertIn("disk2", result["shares"]["Downloads"]["missing"])

    def test_pin_backend_on_other_disk_is_rejected(self):
        self.topology["pins"]["stores"][0]["backends"][0]["pinRoot"] = (
            "/storage/disk2/Movies/.pim-pins"
        )
        with self.assertRaisesRegex(ValueError, "PIN_OTHER_DISK"):
            self.check()


if __name__ == "__main__":
    unittest.main()
