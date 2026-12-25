"""Generic Unraid template, Compose and strict environment/topology overrides."""

import copy
import json
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "production/v2"))
# Imports below require the test-only module search path above.
import service  # noqa: E402
from configuration import Block, inside, load  # noqa: E402


class PortableConfiguration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.base = json.loads((ROOT / "production/v2/config.example.json").read_text())
        self.base["state"] = str(self.root / "state")
        self.path = self.root / "config.json"
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.base))

    def test_blank_env_keeps_json_authoritative(self):
        actual = load(
            self.path,
            environ={
                "SEEDRELAY_CLEANER_ENABLED": "",
                "SEEDRELAY_TOPOLOGY_FILE": "",
            },
        )
        self.assertEqual(actual, self.base)

    def test_every_switch_is_strict_and_readable(self):
        env = {
            "SEEDRELAY_PIM_ENABLED": "true",
            "SEEDRELAY_NOTIFICATIONS_ENABLED": "true",
            "SEEDRELAY_CLEANER_ENABLED": "true",
            "SEEDRELAY_CLEANER_DRY_RUN": "true",
            "SEEDRELAY_CLEANER_SCHEDULE": "03:15",
            "SEEDRELAY_TIMEZONE": "UTC",
        }
        updated = load(self.path, environ=env)
        self.assertTrue(updated["pim_enabled"])
        self.assertTrue(updated["notifications"]["enabled"])
        self.assertTrue(updated["cleaner"]["enabled"])
        self.assertTrue(updated["cleaner"]["dry_run"])
        self.assertEqual(updated["cleaner"]["schedule"], "03:15")
        self.assertEqual(updated["timezone"], "UTC")
        # dry_run=false is parsed both when Cleaner is disabled and when enabled (qBit apply).
        disabled_live = load(
            self.path,
            environ={"SEEDRELAY_CLEANER_ENABLED": "false", "SEEDRELAY_CLEANER_DRY_RUN": "false"},
        )
        self.assertFalse(disabled_live["cleaner"]["enabled"])
        self.assertFalse(disabled_live["cleaner"]["dry_run"])
        enabled_live = load(
            self.path,
            environ={"SEEDRELAY_CLEANER_ENABLED": "true", "SEEDRELAY_CLEANER_DRY_RUN": "false"},
        )
        self.assertTrue(enabled_live["cleaner"]["enabled"])
        self.assertFalse(enabled_live["cleaner"]["dry_run"])
        # Never update the mounted base config when environment switches change.
        self.assertFalse(json.loads(self.path.read_text())["pim_enabled"])
        for bad in ("yes", "1", "TRUE", "False", "false ", "null"):
            with self.subTest(value=bad), self.assertRaisesRegex(Block, "OVERRIDE_BOOLEAN"):
                load(self.path, environ={"SEEDRELAY_CLEANER_ENABLED": bad})
        with self.assertRaisesRegex(Block, "SCHEDULE"):
            load(self.path, environ={"SEEDRELAY_CLEANER_SCHEDULE": "25:99"})

    def test_native_roots_variable_is_strict_and_does_not_mount_disks(self):
        config = load(
            self.path,
            environ={"SEEDRELAY_NATIVE_ROOTS": "/storage/disk1, /storage/cache, /storage/disk3"},
        )
        self.assertEqual(
            config["native_roots"], ["/storage/disk1", "/storage/cache", "/storage/disk3"]
        )
        for bad in (
            "/storage/disk1,,/storage/disk3",
            "/storage/disk1,/storage/disk1",
            "/storage/../root",
            "/storage/disk1,relative",
        ):
            with self.subTest(value=bad), self.assertRaises(Block):
                load(self.path, environ={"SEEDRELAY_NATIVE_ROOTS": bad})
        with self.assertRaisesRegex(Block, "BACKEND_OUTSIDE_NATIVE"):
            load(self.path, environ={"SEEDRELAY_NATIVE_ROOTS": "/storage/other"})

    def test_custom_disk_topology_overrides_original_not_merges(self):
        original = self.base
        topology = {
            key: copy.deepcopy(original[key]) for key in ("native_roots", "pins", "mappings")
        }
        topology["native_roots"] = ["/storage/alpha", "/storage/beta"]
        topology["pins"]["downloadBackends"] = [
            "/storage/alpha/Downloads",
            "/storage/beta/Downloads",
        ]
        for store in topology["pins"]["stores"]:
            for backend in store["backends"]:
                for key in ("mediaRoot", "pinRoot"):
                    backend[key] = backend[key].replace("/storage/disk1/", "/storage/alpha/")
        filename = self.root / "topology.json"
        filename.write_text(json.dumps(topology))
        result = load(
            self.path,
            environ={
                "SEEDRELAY_TOPOLOGY_FILE": str(filename),
                "SEEDRELAY_NOTIFICATIONS_ENABLED": "true",
            },
        )
        self.assertEqual(result["native_roots"], ["/storage/alpha", "/storage/beta"])
        self.assertEqual(result["pins"], topology["pins"])
        self.assertEqual(result["mappings"], topology["mappings"])
        self.assertNotEqual(result["pins"], original["pins"])
        self.assertTrue(result["notifications"]["enabled"])

    def test_invalid_topology_or_outside_config_is_rejected(self):
        file = self.root / "topology.json"
        for data in (
            {},
            {"native_roots": [], "pins": {}, "mappings": {}, "untrusted": {}},
            {"native_roots": [], "pins": {}, "mappings": {}},
        ):
            file.write_text(json.dumps(data))
            with self.assertRaises(Block):
                load(self.path, environ={"SEEDRELAY_TOPOLOGY_FILE": str(file)})
        outside = self.root.parent / ("outside-seedrelay-topology-" + self.root.name + ".json")
        with self.assertRaisesRegex(Block, "TOPOLOGY_FILE"):
            load(self.path, environ={"SEEDRELAY_TOPOLOGY_FILE": str(outside)})
        target = self.root / "target.json"
        target.write_text(
            json.dumps({k: self.base[k] for k in ("native_roots", "pins", "mappings")})
        )
        file.unlink()
        file.symlink_to(target)
        with self.assertRaisesRegex(Block, "TOPOLOGY_FILE"):
            load(self.path, environ={"SEEDRELAY_TOPOLOGY_FILE": str(file)})

    def test_effective_config_is_used_by_node_tick(self):
        c = load(
            self.path,
            environ={"SEEDRELAY_PIM_ENABLED": "true", "SEEDRELAY_CLEANER_SCHEDULE": "02:40"},
        )
        service.prepare(c)
        runtime = self.root / "state/runtime"
        effective = runtime / "effective-config.json"
        self.assertTrue(effective.is_file())
        self.assertEqual(effective.stat().st_mode & 0o777, 0o600)
        self.assertTrue(json.loads(effective.read_text())["pim_enabled"])
        self.assertFalse(json.loads(self.path.read_text())["pim_enabled"])
        called = {}

        class FakeProc:
            def __init__(self, args, env, **kwargs):
                called.update(args=args, env=env)
                Path(env["PIM_RESULT"]).write_text('{"status":"IDLE"}')

            def wait(self):
                return 0

        with (
            patch.object(service, "pim_journals"),
            patch.object(service.subprocess, "Popen", side_effect=FakeProc),
        ):
            self.assertEqual(service.tick(c, str(self.path), 0), {"status": "IDLE"})
        self.assertEqual(called["env"]["SEEDRELAY_CONFIG"], str(effective))
        self.assertEqual(json.loads(Path(called["env"]["SEEDRELAY_CONFIG"]).read_text()), c)

    def test_topology_and_template_not_hardwired_to_tower(self):
        path = ROOT / "production/v2/seedrelay.xml"
        xml = ET.parse(path).getroot()
        self.assertEqual(xml.findtext("Privileged"), "false")
        configs = xml.findall("Config")
        variables = {node.get("Target") for node in configs if node.get("Type") == "Variable"}
        for name in (
            "SEEDRELAY_TOPOLOGY_FILE",
            "SEEDRELAY_NATIVE_ROOTS",
            "SEEDRELAY_NOTIFICATIONS_ENABLED",
            "SEEDRELAY_CLEANER_ENABLED",
            "SEEDRELAY_CLEANER_DRY_RUN",
            "SEEDRELAY_PIM_ENABLED",
            "SEEDRELAY_TIMEZONE",
            "SEEDRELAY_CLEANER_SCHEDULE",
            "SEEDRELAY_CONFIG_FILE",
        ):
            self.assertIn(name, variables)
        self.assertNotIn("disk6", path.read_text())
        self.assertNotIn("Tower", path.read_text())
        docker = (ROOT / "production/v2/compose.yml").read_text()
        self.assertIn("SEEDRELAY_TOPOLOGY_FILE", docker)
        self.assertIn("PIM_POST_IMPORT_CATEGORIES_FILE", variables)
        self.assertIn("PIM_POST_IMPORT_CATEGORIES_FILE", docker)
        policy = json.loads(
            (ROOT / "production/v2/examples/post-import-categories.example.json").read_text()
        )
        self.assertEqual(policy["schema"], 1)
        self.assertFalse(policy["enabled"])
        self.assertEqual(set(policy["rules"]), {"radarr", "sonarr"})
        self.assertNotIn("/mnt/disk1:/storage/disk1", docker)
        physical = (ROOT / "production/v2/compose.physical.example.yml").read_text()
        self.assertIn("/mnt/disk1:/storage/disk1", physical)
        generic = json.loads((ROOT / "production/v2/examples/topology.example.json").read_text())
        self.assertEqual(set(generic), {"native_roots", "pins", "mappings"})

    def test_inside_rejects_root_slash_and_normalizes_trailing_slashes(self):
        self.assertFalse(inside("/anything", "/"))
        self.assertFalse(inside("/anything", "///"))
        self.assertFalse(inside("/", "/"))
        self.assertTrue(inside("/a/b", "/a/"))
        self.assertFalse(inside("/a-other/b", "/a/"))
        for bad in ("/", "/pim-pins/tv/"):
            with self.subTest(path=bad), self.assertRaisesRegex(Block, "INVALID_PATH"):
                self.base["state"] = bad
                self.save()
                load(self.path, environ={})


if __name__ == "__main__":
    unittest.main()
