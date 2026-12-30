"""M1 regression tests: pins without a unique, valid, compatible guard must never be deleted."""

import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "production/v2"))
from backend import engine  # noqa: E402
from cleaning import run  # noqa: E402
from test_v2 import HASH, Fixture  # noqa: E402


def _make_user_owned_tempdir():
    base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    temp = tempfile.TemporaryDirectory(dir=base)
    os.chown(temp.name, -1, os.getegid())
    return temp


class PinGuardProtectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = _make_user_owned_tempdir()
        self.addCleanup(self.temp.cleanup)
        self.f = Fixture(self.temp.name)
        self.addCleanup(self.f.close)

    def test_valid_unique_guard_still_cleans_legitimately(self):
        pin, guard = self.f.pin()
        before_media = engine.sig(self.f.target)
        result = run(self.f.backend(), True)
        self.assertEqual(result["mode"], "completed")
        self.assertFalse(pin.exists())
        self.assertFalse(self.f.source.exists())
        self.assertEqual(engine.read(guard)["status"], "retired")
        self.assertEqual(engine.sig(self.f.target), before_media)
        self.assertEqual(sum(p.endswith("/delete") for p, _ in self.f.posts), 1)

    def test_absent_guard_blocks_before_any_post_or_unlink(self):
        pin, guard = self.f.pin()
        guard.unlink()
        before_pin = engine.sig(pin)
        before_media = engine.sig(self.f.target)

        report = run(self.f.backend(), True)
        self.assertEqual(report["mode"], "audit")
        self.assertEqual(report["selected"], 0)
        self.assertTrue(
            any("PIN_GUARD_" in r for r in report["groups"][0]["reasons"]),
            report["groups"],
        )
        self.assertEqual(self.f.posts, [])
        self.assertTrue(pin.exists())
        self.assertEqual(engine.sig(pin), before_pin)
        self.assertTrue(self.f.source.is_symlink())
        self.assertEqual(engine.sig(self.f.target), before_media)

    def test_retired_or_non_ready_guard_blocks_before_any_post_or_unlink(self):
        for status in ("retired", "migrated", "pending", "invalid"):
            with self.subTest(status=status):
                tmp = _make_user_owned_tempdir()
                f = Fixture(tmp.name)
                try:
                    pin, guard = f.pin()
                    data = engine.read(guard)
                    data["status"] = status
                    engine.durable(guard, data)
                    before_pin = engine.sig(pin)

                    report = run(f.backend(), True)
                    self.assertEqual(report["mode"], "audit")
                    self.assertEqual(report["selected"], 0)
                    self.assertEqual(f.posts, [])
                    self.assertTrue(pin.exists())
                    self.assertEqual(engine.sig(pin), before_pin)
                    self.assertTrue(f.source.is_symlink())
                finally:
                    f.close()
                    tmp.cleanup()

    def test_invalid_or_incompatible_guard_blocks_zero_mutation(self):
        cases = [
            ("wrong_guard_id", lambda g: g.__setitem__("id", "c" * 24)),
            ("wrong_app", lambda g: g.__setitem__("app", "lidarr")),
            ("empty_hashes", lambda g: g.__setitem__("hashes", [])),
            ("incompatible_hashes", lambda g: g.__setitem__("hashes", ["c" * 40])),
            ("incompatible_file_id", lambda g: g.__setitem__("fileId", 999)),
            (
                "wrong_native_pin_name",
                lambda g: g.__setitem__(
                    "nativePin",
                    str(Path(g["nativePin"]).with_name(".pim-seed-" + "c" * 24 + ".keep")),
                ),
            ),
        ]
        for label, mutate in cases:
            with self.subTest(case=label):
                tmp = _make_user_owned_tempdir()
                f = Fixture(tmp.name)
                try:
                    pin, guard = f.pin()
                    data = engine.read(guard)
                    mutate(data)
                    engine.durable(guard, data)
                    before_pin = engine.sig(pin)

                    report = run(f.backend(), True)
                    self.assertEqual(report["mode"], "audit")
                    self.assertEqual(report["selected"], 0)
                    self.assertEqual(f.posts, [])
                    self.assertTrue(pin.exists())
                    self.assertEqual(engine.sig(pin), before_pin)
                    self.assertTrue(f.source.is_symlink())
                finally:
                    f.close()
                    tmp.cleanup()

    def test_ambiguous_conflicting_guards_for_same_pin_block_zero_mutation(self):
        pin, guard = self.f.pin()
        # Second ready guard in sonarr guardRoot claiming the exact same pin/id.
        sonarr_guard = Path(self.f.config["state"]) / "pim/sonarr/state/guards" / guard.name
        g2 = engine.read(guard)
        g2["app"] = "sonarr"
        g2["episodeIds"] = [42]
        engine.durable(sonarr_guard, g2)

        report = run(self.f.backend(), True)
        self.assertEqual(report["mode"], "audit")
        self.assertEqual(report["selected"], 0)
        self.assertEqual(self.f.posts, [])
        self.assertTrue(pin.exists())
        self.assertTrue(self.f.source.is_symlink())
        self.assertEqual(engine.read(guard)["status"], "ready")
        self.assertEqual(engine.read(sonarr_guard)["status"], "ready")

    def test_adjacent_historical_pin_in_store_without_guard_is_preserved(self):
        isolated, guard = self.f.pin()
        adjacent_in_store = self.f.pins / (".pim-seed-" + "d" * 24 + ".keep")
        os.link(isolated, adjacent_in_store)
        before_isolated = engine.sig(isolated)
        before_adj = engine.sig(adjacent_in_store)
        before_media = engine.sig(self.f.target)

        report = run(self.f.backend(), True)
        self.assertEqual(report["mode"], "audit")
        self.assertEqual(report["selected"], 0)
        self.assertTrue(
            any("PIN_GUARD_" in r for r in report["groups"][0]["reasons"]),
            report["groups"],
        )
        self.assertEqual(self.f.posts, [])
        self.assertTrue(isolated.exists())
        self.assertEqual(engine.sig(isolated), before_isolated)
        self.assertTrue(adjacent_in_store.exists())
        self.assertEqual(engine.sig(adjacent_in_store), before_adj)
        self.assertEqual(engine.sig(self.f.target), before_media)
        self.assertEqual(engine.read(guard)["status"], "ready")

    def test_adjacent_historical_pin_in_media_dir_in_cleaner_tower_is_preserved(self):
        # Simulate host Cleaner (engine.Tower) scanning a historical pin in media dir
        # without a guard; plans() and filesystem_stage() must both refuse to unlink it.
        pin = self.f.media / ".pim-seed-historical-legacy.keep"
        os.link(self.f.target, pin)
        before_pin = engine.sig(pin)
        node = {
            "key": f"{before_pin[0]}:{before_pin[1]}",
            "signature": before_pin,
            "size": self.f.target.stat().st_size,
            "allocated": 4096,
            "nlink": 2,
            "aliases": [
                {"path": str(self.f.target), "role": "media", "signature": before_pin},
                {"path": str(pin), "role": "pin", "signature": before_pin},
            ],
            "links": [
                {
                    "path": str(self.f.source),
                    "signature": engine.sig(self.f.source),
                    "raw": str(pin),
                    "cleanup_proven": True,
                    "owners": [HASH],
                }
            ],
            "guards": [],
            "media": [{"app": "radarr", "entity": 1, "file": 10, "native": str(self.f.target)}],
            "hashes": [HASH],
            "proof": "current",
            "pool": str(self.f.root / "disk"),
        }
        snap = {
            "nodes": {node["key"]: node},
            "torrents": copy.deepcopy(self.f.ts),
            "owners": {HASH: [node["key"]]},
            "errors": [],
        }
        cfg = json.loads((ROOT / "production/config/cleaner.example.json").read_text())
        cfg.update(enabled=True, dry_run=False, native_roots=[str(self.f.root / "disk")])
        groups = engine.plans(snap, cfg)
        self.assertEqual(len(groups), 1)
        self.assertTrue(groups[0]["reasons"], groups[0])
        self.assertEqual(engine.eligible_groups(groups, cfg), [])

        # Direct filesystem_stage / api_stage must also fail closed before any POST or unlink.
        posts = []

        class NoMutationAPI:
            c = cfg
            pc = {"downloadsHostRoot": str(self.f.download)}
            qname = "qbit"

            def download_roots(self):
                return [str(self.f.download)]

            def q(self, *a, **kw):
                posts.append(("q", a))
                return []

            def mutation(self, *a, **kw):
                posts.append(("mutation", a))

        jp = Path(self.f.config["state"]) / "cleaner/direct-journal.json"
        j = {
            "id": "direct-tx",
            "phase": "prepared",
            "groups": groups,
            "removed": [],
            "unlinked": [],
            "delete_intent": None,
            "unlink_intent": None,
        }
        with self.assertRaises(engine.Block):
            engine.api_stage(NoMutationAPI(), copy.deepcopy(j), jp)
        with self.assertRaises(engine.Block):
            engine.filesystem_stage(NoMutationAPI(), copy.deepcopy(j), jp, external_exclusion=False)
        self.assertEqual(posts, [])
        self.assertTrue(pin.exists())
        self.assertEqual(engine.sig(pin), before_pin)
        self.assertTrue(self.f.source.exists())

    def test_direct_api_and_filesystem_stage_refuse_24hex_pin_without_guard(self):
        pin, guard = self.f.pin()
        guard.unlink()
        b = self.f.backend()
        snap = b.scan()
        groups = engine.plans(snap, b.c)
        j = {
            "id": "direct-24hex",
            "phase": "prepared",
            "groups": groups,
            "removed": [],
            "unlinked": [],
            "delete_intent": None,
            "unlink_intent": None,
        }
        jp = b.state / "direct-24hex.json"
        with self.assertRaises(engine.Block):
            engine.api_stage(b, copy.deepcopy(j), jp)
        with self.assertRaises(engine.Block):
            engine.filesystem_stage(b, copy.deepcopy(j), jp, external_exclusion=False)
        self.assertEqual(self.f.posts, [])
        self.assertTrue(pin.exists())
        self.assertTrue(self.f.source.is_symlink())


if __name__ == "__main__":
    unittest.main()
