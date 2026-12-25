"""Optional Unraid notifier integration: no Docker socket, token, or host access."""

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import service
from configuration import Block, load
from notifications import enqueue, observe, summary
from test_v2 import ROOT

rel_path = ROOT / "production/v2/host/unraid-notify-relay.py"
spec = importlib.util.spec_from_file_location("seedrelay_unraid_relay", rel_path)
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = json.loads((ROOT / "production/v2/config.example.json").read_text())
        self.config["state"] = str(self.root / "state")
        self.pending = self.root / "state/notifications/pending"

    def test_default_off_creates_nothing(self):
        self.assertFalse(self.config["notifications"]["enabled"])
        self.assertFalse(enqueue(self.config, "cleaner", "2026-11-12", summary()))
        self.assertFalse(self.pending.exists())

    def test_config_toggle_only_bool_and_unraid_provider(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            for value in (True, False):
                self.config["notifications"]["enabled"] = value
                path.write_text(json.dumps(self.config))
                self.assertIs(load(path)["notifications"]["enabled"], value)
            for value in (1, "true", None, []):
                self.config["notifications"]["enabled"] = value
                path.write_text(json.dumps(self.config))
                with self.assertRaisesRegex(Block, "NOTIFICATIONS_CONFIG"):
                    load(path)
            self.config["notifications"] = {"enabled": True, "provider": "telegram"}
            path.write_text(json.dumps(self.config))
            with self.assertRaisesRegex(Block, "NOTIFICATIONS_CONFIG"):
                load(path)

    def test_daily_rollup_and_relay_at_most_once(self):
        self.config["notifications"]["enabled"] = True
        aggregate = summary()
        observe(
            aggregate,
            {
                "mode": "completed",
                "groups": 1,
                "removed_torrents": 2,
                "removed_entries": 3,
                "removed_names": ["Movie A", "Movie B"],
            },
        )
        observe(
            aggregate,
            {
                "mode": "audit",
                "groups": [{"reasons": []}] * 4,
                "errors": [{"reason": "GUARD_UNRESOLVED"}],
            },
        )
        aggregate["pool_free_delta_observed"] = {"/storage/disk1": 1073741824}
        self.assertTrue(enqueue(self.config, "cleaner", "2026-11-12", aggregate))
        self.assertFalse(enqueue(self.config, "cleaner", "2026-11-12", aggregate))
        calls = []

        def fake_run(args, **kwargs):
            calls.append((args, kwargs))
            return SimpleNamespace(returncode=0)

        status = relay.drain(self.root / "state/notifications", fake_run)
        self.assertEqual(status["sent"], 1)
        self.assertEqual(status["failed"], 0)
        args = calls[0][0]
        self.assertEqual(args[0], relay.NATIVE_NOTIFY)
        self.assertEqual(args[args.index("-i") + 1], "warning 4")
        message = args[args.index("-m") + 1]
        for phrase in ("Movie A", "Movie B", "2", "1.00 Gio", "GUARD_UNRESOLVED"):
            self.assertIn(phrase, message)
        self.assertEqual(relay.drain(self.root / "state/notifications", fake_run)["sent"], 0)
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.pending.joinpath("cleaner-2026-11-12.json").exists())
        self.assertFalse(enqueue(self.config, "cleaner", "2026-11-12", aggregate))

    def test_cleaner_without_removal_still_notifies(self):
        self.config["notifications"]["enabled"] = True
        self.assertTrue(enqueue(self.config, "cleaner", "2026-11-13", summary()))
        data = json.loads((self.pending / "cleaner-2026-11-13.json").read_text())
        self.assertEqual(data["severity"], "normal")
        self.assertIn("aucune suppression", data["message"])

    def test_deferred_warning_not_falsely_completed(self):
        self.config["notifications"]["enabled"] = True
        self.assertTrue(
            enqueue(self.config, "cleaner", "2026-11-14", summary(), code="PIM_QUEUE_BUSY")
        )
        d = json.loads((self.pending / "cleaner-2026-11-14.json").read_text())
        self.assertEqual(d["severity"], "warning")
        self.assertIn("report différé", d["message"])
        self.assertIn("PIM_QUEUE_BUSY", d["message"])

    def test_critical_disarm_creates_alert(self):
        self.config["notifications"]["enabled"] = True
        service.disarm(self.config, "PIM_FATAL")
        p = list(self.pending.glob("critical-*.json"))
        self.assertEqual(len(p), 1)
        self.assertIn("PIM_FATAL", json.loads(p[0].read_text())["message"])
        self.assertEqual(json.loads(p[0].read_text())["severity"], "alert")
        self.assertTrue((self.root / "state/DISARMED.json").exists())

    def test_dispatch_failure_no_retry_or_duplicates(self):
        self.config["notifications"]["enabled"] = True
        enqueue(self.config, "cleaner", "2026-11-14", summary())
        calls = []

        def fail(args, **kwargs):
            calls.append(args)
            return SimpleNamespace(returncode=7)

        s = relay.drain(self.root / "state/notifications", fail)
        self.assertEqual(s["failed"], 1)
        self.assertTrue((self.root / "state/notifications/failed/cleaner-2026-11-14.json").exists())
        self.assertEqual(relay.drain(self.root / "state/notifications", fail)["sent"], 0)
        self.assertEqual(len(calls), 1)

    def test_invalid_notice_cannot_execute(self):
        self.config["notifications"]["enabled"] = True
        enqueue(self.config, "cleaner", "2026-11-14", summary())
        p = self.pending / "cleaner-2026-11-14.json"
        p.write_text('{"schema": 1, "severity":"warning", "subject":"x"}')
        calls = []
        status = relay.drain(self.root / "state/notifications", lambda *a, **kw: calls.append(a))
        self.assertEqual(status["failed"], 1)
        self.assertEqual(calls, [])

    def test_relay_does_not_follow_symlink_requests(self):
        self.config["notifications"]["enabled"] = True
        self.pending.mkdir(parents=True)
        (self.pending / "cleaner-2026-11-14.json").symlink_to("/etc/passwd")
        self.assertEqual(relay.drain(self.root / "state/notifications")["sent"], 0)

    def test_cleaner_rollup_preserves_names_across_group_runs(self):
        self.config["cleaner"]["max_groups_per_run"] = None
        result = summary()
        reports = [
            {
                "mode": "completed",
                "groups": 1,
                "removed_torrents": 1,
                "removed_names": ["Movie A"],
                "removed_entries": 2,
            },
            {
                "mode": "completed",
                "groups": 1,
                "removed_torrents": 1,
                "removed_names": ["Movie B"],
                "removed_entries": 3,
            },
            {
                "mode": "audit",
                "groups": [{"reasons": ["ratio"]}],
                "errors": [{"reason": "GUARD_UNRESOLVED"}],
            },
        ]
        with patch.object(service, "Backend"), patch.object(service, "run", side_effect=reports):
            self.assertEqual(service.run_scheduled_cleaner(self.config, result), 2)
        self.assertEqual(result["removed_torrents"], 2)
        self.assertEqual(result["removed_entries"], 5)
        self.assertEqual(result["deleted_names"], ["Movie A", "Movie B"])
        self.assertEqual(result["errors"], ["GUARD_UNRESOLVED"])

    def test_critical_16hex_and_bounded_decimal_end_to_end_drain_and_dedup(self):

        self.config["notifications"]["enabled"] = True
        ctx = {"transaction": "tx-relay-1", "blocked_action": "unlink (movie.mkv)"}
        self.assertTrue(enqueue(self.config, "critical", code="FILESYSTEM_CHANGED", context=ctx))
        hex_files = list(self.pending.glob("critical-*.json"))
        self.assertEqual(len(hex_files), 1)
        self.assertRegex(hex_files[0].name, r"\Acritical-[0-9a-f]{16}\.json\Z")

        # Bounded legacy decimal ID is also accepted.
        legacy_dec = self.pending / "critical-1733214283000000000.json"
        legacy_dec.write_text(hex_files[0].read_text())

        # Invalid names (wrong hex length, non-hex, unbounded decimal) and symlinks must be ignored.
        invalid_names = [
            "critical-0123456789abcde.json",
            "critical-0123456789abcdef0.json",
            "critical-0123456789abcdez.json",
            "critical-" + "1" * 25 + ".json",
        ]
        for name in invalid_names:
            (self.pending / name).write_text(hex_files[0].read_text())
        (self.pending / "critical-0123456789abcdef.json").symlink_to("/etc/passwd")

        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return SimpleNamespace(returncode=0)

        status = relay.drain(self.root / "state/notifications", fake_run)
        self.assertEqual(status, {"sent": 2, "failed": 0, "uncertain": 0})
        self.assertEqual(len(calls), 2)
        for name in invalid_names:
            self.assertTrue((self.pending / name).exists())
        self.assertTrue((self.pending / "critical-0123456789abcdef.json").is_symlink())

        # Deduplicated: re-enqueueing the same alert does not create a duplicate, and drain sends 0.
        self.assertFalse(enqueue(self.config, "critical", code="FILESYSTEM_CHANGED", context=ctx))
        self.assertEqual(relay.drain(self.root / "state/notifications", fake_run)["sent"], 0)
        self.assertEqual(len(calls), 2)

    def test_disarm_spool_failure_persists_and_retries_on_restart_without_rearm(self):
        self.config["notifications"]["enabled"] = True
        self.config["cleaner"]["enabled"] = True
        self.config["cleaner"]["schedule"] = "00:00"
        cfg_path = self.root / "config.json"
        cfg_path.write_text(json.dumps(self.config))
        ctx = {"transaction": "tx-spool-fail", "blocked_action": "unlink (movie.mkv)"}

        with patch.object(service, "enqueue", side_effect=OSError("spool-unavailable")):
            service.disarm(self.config, "FILESYSTEM_CHANGED", context=ctx)

        self.assertTrue((self.root / "state/DISARMED.json").exists())
        pending_marker = self.root / "state/CRITICAL_ALERT_PENDING.json"
        self.assertTrue(pending_marker.is_file())
        self.assertEqual(list(self.pending.glob("critical-*.json")), [])

        # Simulate service restart while DISARMED: retries pending alert, does NOT run PIM/Cleaner.
        with (
            patch.object(service, "verify_image"),
            patch.object(service, "tick") as mock_tick,
            patch.object(service, "run_scheduled_cleaner") as mock_cleaner,
            patch.object(service, "STOP", False),
            patch.object(
                service.time, "sleep", side_effect=lambda *_: setattr(service, "STOP", True)
            ),
            patch.object(sys, "argv", ["service.py", "serve", "--config", str(cfg_path)]),
        ):
            service.main()
            mock_tick.assert_not_called()
            mock_cleaner.assert_not_called()

        self.assertFalse(pending_marker.exists())
        self.assertTrue((self.root / "state/DISARMED.json").exists())
        spooled = list(self.pending.glob("critical-*.json"))
        self.assertEqual(len(spooled), 1)
        self.assertFalse(service.retry_pending_critical(self.config))

        # Real relay drain delivers once, and subsequent enqueue/retry produces no duplicates.
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return SimpleNamespace(returncode=0)

        self.assertEqual(relay.drain(self.root / "state/notifications", fake_run)["sent"], 1)
        self.assertEqual(len(calls), 1)
        self.assertFalse(enqueue(self.config, "critical", code="FILESYSTEM_CHANGED", context=ctx))
        self.assertEqual(relay.drain(self.root / "state/notifications", fake_run)["sent"], 0)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
