"""RC1.6 policy parity: null means no group cap, never relaxed eligibility."""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import service
from configuration import Block, load
from test_v2 import ROOT, Fixture


class Limit(unittest.TestCase):
    def test_json_limits(self):
        config = json.loads((ROOT / "production/v2/config.example.json").read_text())
        self.assertIsNone(config["cleaner"]["max_groups_per_run"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            for limit in (None, 1, 150):
                config["cleaner"]["max_groups_per_run"] = limit
                path.write_text(json.dumps(config))
                self.assertEqual(load(path)["cleaner"]["max_groups_per_run"], limit)
            for limit in (0, -1, True, False, "null", 1.5):
                config["cleaner"]["max_groups_per_run"] = limit
                path.write_text(json.dumps(config))
                with self.assertRaisesRegex(Block, "POLICY_LIMIT"):
                    load(path)

    def test_scheduler_unlimited_and_finite(self):
        for limit, expected in ((None, 105), (2, 2)):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as directory:
                config = {"state": directory, "cleaner": {"max_groups_per_run": limit}}
                reports = [{"mode": "completed"}] * 105 + [{"mode": "audit"}]
                with (
                    patch.object(service, "STOP", False),
                    patch.object(service, "Backend") as backend,
                    patch.object(service, "run", side_effect=reports) as run,
                ):
                    self.assertEqual(service.run_scheduled_cleaner(config), expected)
                    self.assertEqual(run.call_count, 106 if limit is None else 2)
                    self.assertEqual(backend.call_count, run.call_count)

    def test_failure_and_stop_do_not_advance_to_another_group(self):
        with tempfile.TemporaryDirectory() as directory:
            config = {"state": directory, "cleaner": {"max_groups_per_run": None}}
            with (
                patch.object(service, "STOP", False),
                patch.object(service, "Backend"),
                patch.object(service, "run", side_effect=Block("PROOF_CHANGED")) as run,
            ):
                with self.assertRaisesRegex(Block, "PROOF_CHANGED"):
                    service.run_scheduled_cleaner(config)
                self.assertEqual(run.call_count, 1)
            with patch.object(service, "STOP", True), patch.object(service, "run") as run:
                self.assertEqual(service.run_scheduled_cleaner(config), 0)
                run.assert_not_called()

    def test_real_collector_unlimited_still_blocks_ineligible_cross_seed(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(directory)
            try:
                fixture.pin()
                fixture.config["cleaner"]["max_groups_per_run"] = None
                extra = copy.deepcopy(fixture.ts[0])
                extra.update(hash="c" * 40, ratio=0.5)
                fixture.ts.append(extra)
                self.assertEqual(
                    service.run_scheduled_cleaner(fixture.config, exclusion=fixture.exclusion), 0
                )
                self.assertEqual(fixture.posts, [])
                self.assertTrue(fixture.source.exists())
                self.assertEqual(len(fixture.ts), 2)
            finally:
                fixture.close()

    def test_real_cleanup_then_empty_scan_terminates(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(directory)
            try:
                pin, guard = fixture.pin()
                before = service.engine.sig(fixture.target)
                fixture.config["cleaner"]["max_groups_per_run"] = None
                self.assertEqual(
                    service.run_scheduled_cleaner(fixture.config, exclusion=fixture.exclusion), 1
                )
                self.assertEqual(service.engine.sig(fixture.target), before)
                self.assertFalse(pin.exists())
                self.assertEqual(service.engine.read(guard)["status"], "retired")
                self.assertEqual(sum(p.endswith("/delete") for p, _ in fixture.posts), 1)
            finally:
                fixture.close()
