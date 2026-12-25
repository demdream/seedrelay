"""V2 late-cross-seed scheduler is idle-only, bounded and fail-closed."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "production/v2"))
import service  # noqa: E402
from configuration import Block, load  # noqa: E402


class LateScheduler(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = json.loads((ROOT / "production/v2/config.example.json").read_text())
        self.config["state"] = str(self.root / "state")
        self.path = self.root / "config.json"
        self.policy = self.root / "categories.json"
        self.policy.write_text('{"schema":1,"enabled":true}')
        self.env = {"PIM_POST_IMPORT_CATEGORIES_FILE": str(self.policy)}
        self.store()

    def store(self):
        self.path.write_text(json.dumps(self.config))

    def enabled(self):
        self.config["pim_enabled"] = True
        self.config["late_crossseed"]["enabled"] = True
        self.store()
        return load(self.path, environ=self.env)

    def test_disabled_by_default_and_backwards_compatible(self):
        c = load(self.path, environ={})
        self.assertFalse(c["late_crossseed"]["enabled"])
        self.assertTrue(c["late_crossseed"]["dry_run"])
        self.assertIsNone(service.run_late_if_due(c, 9, clock=100))
        del self.config["late_crossseed"]
        self.store()
        old = load(self.path, environ={})
        self.assertFalse(old["late_crossseed"]["enabled"])
        self.assertEqual(old["late_crossseed"]["max_changes_per_run"], 1)

    def test_enabled_requires_pim_and_explicit_valid_same_directory_policy(self):
        self.config["late_crossseed"]["enabled"] = True
        self.store()
        with self.assertRaisesRegex(Block, "LATE_REQUIRES_PIM"):
            load(self.path, environ=self.env)
        self.config["pim_enabled"] = True
        self.store()
        with self.assertRaisesRegex(Block, "LATE_POLICY_REQUIRED"):
            load(self.path, environ={})
        with self.assertRaisesRegex(Block, "LATE_POLICY_FILE"):
            load(self.path, environ={"PIM_POST_IMPORT_CATEGORIES_FILE": "/etc/passwd"})
        self.assertTrue(load(self.path, environ=self.env)["late_crossseed"]["enabled"])

    def test_invalid_thresholds_and_environment_overrides_fail_closed(self):
        for name, value in [
            ("interval_minutes", 0),
            ("interval_minutes", 1441),
            ("max_changes_per_run", 6),
            ("max_changes_per_run", True),
            ("min_age_seconds", 299),
            ("min_age_seconds", "3600"),
        ]:
            with self.subTest(name=name, value=value):
                current = self.config["late_crossseed"][name]
                self.config["late_crossseed"][name] = value
                self.store()
                with self.assertRaisesRegex(Block, "LATE_CROSSSEED_CONFIG"):
                    load(self.path, environ={})
                self.config["late_crossseed"][name] = current
        self.store()
        self.assertFalse(
            load(
                self.path,
                environ={
                    "SEEDRELAY_LATE_CROSSSEED_DRY_RUN": "false",
                },
            )["late_crossseed"]["dry_run"]
        )
        with self.assertRaisesRegex(Block, "OVERRIDE_BOOLEAN"):
            load(self.path, environ={"SEEDRELAY_LATE_CROSSSEED_ENABLED": "yes"})

    def test_due_only_once_per_interval_and_survives_restart(self):
        c = self.enabled()
        calls = []

        def fake(_config, fd):
            calls.append(fd)
            return {"status": "DRY_RUN", "eligible": 2, "changed": 0}

        self.assertEqual(service.run_late_if_due(c, 9, clock=1000, runner=fake)["eligible"], 2)
        self.assertIsNone(service.run_late_if_due(c, 9, clock=1100, runner=fake))
        self.assertIsNone(service.run_late_if_due(c, 9, clock=2799, runner=fake))
        self.assertEqual(service.run_late_if_due(c, 9, clock=2800, runner=fake)["eligible"], 2)
        self.assertEqual(calls, [9, 9])
        path = Path(c["state"]) / "late-crossseed/schedule.json"
        self.assertEqual(json.loads(path.read_text())["next_attempt_at"], 4600)

    def test_uncertain_mutation_latches_feature_not_global_pim(self):
        c = self.enabled()
        calls = []

        def broken(_config, _fd):
            calls.append("called")
            raise RuntimeError("LATE_PROOF_CHANGED")

        result = service.run_late_if_due(c, 9, clock=5000, runner=broken)
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertTrue((Path(c["state"]) / "late-crossseed/REVIEW_REQUIRED.json").exists())
        self.assertFalse((Path(c["state"]) / "DISARMED.json").exists())
        self.assertIsNone(service.run_late_if_due(c, 9, clock=10000, runner=broken))
        self.assertEqual(calls, ["called"])

    def test_real_supervisor_child_contract_preserves_lock_and_effective_config(self):
        c = self.enabled()
        runtime = Path(c["state"]) / "runtime"
        runtime.mkdir(parents=True)
        (runtime / "effective-config.json").write_text(json.dumps(c))
        (runtime / "pins.json").write_text("{}")
        seen = []

        def fake_launch(argv, **kwargs):
            seen.append((argv, kwargs))
            self.assertEqual(kwargs["pass_fds"], (11,))
            self.assertTrue(kwargs["start_new_session"])
            self.assertEqual(
                kwargs["env"]["SEEDRELAY_CONFIG"], str(runtime / "effective-config.json")
            )
            self.assertEqual(kwargs["env"]["PIM_POST_IMPORT_CATEGORIES_FILE"], str(self.policy))
            self.assertEqual(
                kwargs["env"]["PIM_QBIT_CONFIG"],
                str(ROOT / "production/v2/qbit-config.js"),
            )
            receipt = Path(kwargs["env"]["SEEDRELAY_LATE_RESULT"])
            receipt.write_text(json.dumps({"status": "DRY_RUN", "eligible": 0, "changed": 0}))
            proc = MagicMock()
            proc.wait.return_value = 0
            return proc

        with (
            patch.dict("os.environ", self.env),
            patch.object(service.subprocess, "Popen", side_effect=fake_launch),
        ):
            result = service.run_late_crossseed(c, 11)
        self.assertEqual(result["status"], "DRY_RUN")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0][0], "node")
        self.assertTrue(seen[0][0][1].endswith("/production/v2/late-crossseed.js"))

    def test_ingested_blocked_done_never_invoke_reconciliation(self):
        c = self.enabled()
        for status in ("INGESTED", "BLOCKED", "DONE", "FATAL"):
            with (
                self.subTest(status=status),
                patch.object(
                    service, "run_late_if_due", side_effect=AssertionError("must not scan")
                ),
            ):
                self.assertIsNone(service.idle_late_checkpoint(c, 9, status))
        with patch.object(service, "run_late_if_due", return_value={"status": "DRY_RUN"}) as call:
            self.assertEqual(service.idle_late_checkpoint(c, 9, "IDLE"), {"status": "DRY_RUN"})
            call.assert_called_once_with(c, 9)


if __name__ == "__main__":
    unittest.main()
