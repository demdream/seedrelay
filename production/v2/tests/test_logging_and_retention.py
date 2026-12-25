"""Tests for structured logging, sanitization, retention, DST, CLI contracts, and V2 upgrade."""

import errno
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "production/v2"))

import logging_v2  # noqa: E402
import notifications  # noqa: E402
import retention  # noqa: E402
import service  # noqa: E402
from configuration import Block, load  # noqa: E402

rel_path = ROOT / "production/v2/host/unraid-notify-relay.py"
_spec = importlib.util.spec_from_file_location("seedrelay_unraid_relay_test", rel_path)
relay = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(relay)


class LoggingAndSanitizationTests(unittest.TestCase):
    def test_log_level_validation_and_upgrade_compat(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = json.loads((ROOT / "production/v2/config.example.json").read_text())
            # Simulate preview.12 config without logging/retention keys
            cfg.pop("logging", None)
            cfg.pop("retention", None)
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(cfg))
            loaded = load(cfg_path, environ={})
            self.assertEqual(loaded["logging"]["level"], "INFO")
            self.assertEqual(loaded["retention"]["logs_days"], 30)
            self.assertEqual(loaded["retention"]["cleaner_reports_days"], 90)
            self.assertEqual(loaded["retention"]["sent_notifications_days"], 90)

            for raw, norm in (
                ("debug", "DEBUG"),
                ("INFO", "INFO"),
                ("warning", "WARN"),
                ("ERROR", "ERROR"),
            ):
                self.assertEqual(
                    load(cfg_path, environ={"SEEDRELAY_LOG_LEVEL": raw})["logging"]["level"], norm
                )
            for bad in ("TRACE", "VERBOSE", "1", "INFO\nERROR"):
                with self.assertRaisesRegex(Block, "INVALID_LOG_LEVEL"):
                    load(cfg_path, environ={"SEEDRELAY_LOG_LEVEL": bad})

    def test_debug_redacts_secrets_paths_urls_media_and_blocks_injection(self):
        out = io.StringIO()
        err = io.StringIO()
        cfg = {"logging": {"level": "DEBUG"}}
        with redirect_stdout(out), redirect_stderr(err):
            logging_v2.log_event(
                "cleaner",
                "debug_probe",
                level="DEBUG",
                config=cfg,
                title="Secret.Movie.2026.1080p",
                removed_names=["Secret.Movie.2026.1080p"],
                save_path="/storage/disk1/Movies/Secret.Movie.mkv",
                url="http://user:supersecret@radarr:7878/api/v3",
                hash="a" * 40,
                raw_msg=(
                    'ok\n{"ts":"fake","level":"ERROR","event":"forged"}\r\n'
                    "https://qbit:pass@host/api /mnt/user/private/file.mkv"
                ),
                error=logging_v2.safe_error_code(
                    RuntimeError("boom http://secret:key@host /data/x\nforged")
                ),
            )
        raw = out.getvalue()
        self.assertEqual(err.getvalue(), "")
        lines = [line for line in raw.strip().splitlines() if line]
        self.assertEqual(len(lines), 1)  # Injection did not create a second log line
        rec = json.loads(lines[0])
        self.assertEqual(rec["level"], "DEBUG")
        self.assertEqual(rec["component"], "cleaner")
        self.assertEqual(rec["event"], "debug_probe")
        for forbidden in (
            "Secret.Movie",
            "supersecret",
            "qbit:pass",
            "/storage/disk1",
            "/mnt/user/private",
            "a" * 40,
            "radarr:7878",
        ):
            self.assertNotIn(forbidden, raw)
        self.assertEqual(rec["error"], "RuntimeError")

    def test_cli_validate_and_audit_stdout_is_pure_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = json.loads((ROOT / "production/v2/config.example.json").read_text())
            cfg["state"] = str(root / "state")
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps(cfg))
            out = io.StringIO()
            err = io.StringIO()
            fake_report = {
                "mode": "audit",
                "selected": 2,
                "groups": [{"reasons": []}, {"reasons": []}],
                "errors": [],
            }
            with (
                patch.object(sys, "argv", ["service.py", "audit", "--config", str(cfg_path)]),
                patch.object(service, "verify_image"),
                patch.object(service, "Backend"),
                patch.object(service, "run", return_value=fake_report),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                try:
                    service.main()
                finally:
                    logging_v2.set_force_stderr(False)
            cli_out = json.loads(out.getvalue())
            self.assertEqual(cli_out, {"status": "audit", "selected": 2, "groups": 2})
            err_lines = [json.loads(line) for line in err.getvalue().strip().splitlines() if line]
            events = [line["event"] for line in err_lines]
            self.assertIn("cleaner_audit_start", events)
            self.assertIn("cleaner_audit_end", events)

    def test_dst_schedule_and_next_cleaner_run(self):
        cfg = {
            "timezone": "Europe/Paris",
            "cleaner": {"enabled": True, "schedule": "02:30"},
        }
        # Spring forward in Europe/Paris: 2026-03-29 02:00 -> 03:00
        before_spring = datetime(2026, 3, 29, 1, 30, tzinfo=ZoneInfo("Europe/Paris"))
        self.assertFalse(service.cleaner_due(cfg, before_spring, "2026-03-28"))
        after_spring = datetime(2026, 3, 29, 3, 5, tzinfo=ZoneInfo("Europe/Paris"))
        self.assertTrue(service.cleaner_due(cfg, after_spring, "2026-03-28"))
        # Fall back in Europe/Paris: 2026-10-25 02:00 repeated; runs once per local date
        fall_first = datetime(2026, 10, 25, 2, 35, fold=0, tzinfo=ZoneInfo("Europe/Paris"))
        self.assertTrue(service.cleaner_due(cfg, fall_first, "2026-10-24"))
        fall_second = datetime(2026, 10, 25, 2, 35, fold=1, tzinfo=ZoneInfo("Europe/Paris"))
        self.assertFalse(service.cleaner_due(cfg, fall_second, "2026-10-25"))
        # next_cleaner_run returns next day when already past schedule
        nxt = service.next_cleaner_run(cfg, now=after_spring)
        self.assertTrue(nxt.startswith("2026-03-30T02:30:00"))
        self.assertIsNone(
            service.next_cleaner_run(
                {"timezone": "UTC", "cleaner": {"enabled": False, "schedule": "02:30"}}
            )
        )


class RetentionAndRelayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.state = self.root / "state"
        self.cfg = json.loads((ROOT / "production/v2/config.example.json").read_text())
        self.cfg["state"] = str(self.state)
        self.cfg["notifications"]["enabled"] = True
        service.prepare(self.cfg)

    def test_retention_boundaries_symlinks_unknown_and_critical_state_preserved(self):
        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        today = now_dt.date()

        radarr_logs = self.state / "pim/radarr/logs"
        f_keep_30 = radarr_logs / f"active-{(today - timedelta(days=30)).isoformat()}.jsonl"
        f_purge_31 = radarr_logs / f"active-{(today - timedelta(days=31)).isoformat()}.jsonl"
        f_unknown = radarr_logs / "custom-keep.txt"
        secret_target = self.root / "do-not-delete.txt"
        secret_target.write_text("important")
        f_symlink = radarr_logs / "active-2020-01-01.jsonl"
        f_symlink.symlink_to(secret_target)
        for p in (f_keep_30, f_purge_31, f_unknown):
            p.write_text("{}\n")

        # Cleaner daily reports: 90d keep, 91d purge, latest-audit.json untouched
        reports_dir = self.state / "cleaner/reports"
        r_keep_90 = reports_dir / f"cleaner-{(today - timedelta(days=90)).isoformat()}.json"
        r_purge_91 = reports_dir / f"cleaner-{(today - timedelta(days=91)).isoformat()}.json"
        latest_audit = self.state / "cleaner/latest-audit.json"
        for p in (r_keep_90, r_purge_91, latest_audit):
            p.write_text("{}")

        # Critical state files must never be touched
        disarm = self.state / "DISARMED.json"
        job = self.state / "queue/jobs" / ("a" * 64 + ".json")
        guard = self.state / "pim/radarr/state/guards/g.json"
        for p in (disarm, job, guard):
            p.write_text("{}")
            os.utime(p, (now_ts - 200 * 86400, now_ts - 200 * 86400))

        stats = retention.run_retention(self.cfg, now_epoch=now_ts, respect_baseline=False)
        self.assertEqual(stats["logs_pruned"], 1)
        self.assertEqual(stats["reports_pruned"], 1)
        self.assertEqual(stats["skipped_unsafe"], 1)
        self.assertTrue(f_keep_30.exists())
        self.assertFalse(f_purge_31.exists())
        self.assertTrue(f_unknown.exists())
        self.assertTrue(secret_target.exists())
        self.assertTrue(f_symlink.is_symlink())
        self.assertTrue(r_keep_90.exists())
        self.assertFalse(r_purge_91.exists())
        self.assertTrue(latest_audit.exists())
        self.assertTrue(disarm.exists())
        self.assertTrue(job.exists())
        self.assertTrue(guard.exists())

    def test_cumulative_jsonl_rotation_and_first_deploy_safety(self):
        self.cfg["retention"]["jsonl_max_bytes"] = 100
        self.cfg["retention"]["jsonl_max_files"] = 2
        qlogs = self.state / "queue/logs"
        worker_log = qlogs / "worker.jsonl"
        # Under limit -> untouched on first deploy
        worker_log.write_text('{"ok":1}\n')
        stats1 = retention.run_retention(self.cfg)
        self.assertEqual(stats1["jsonl_rotated"], 0)
        self.assertTrue(worker_log.exists())

        # Over limit -> rotated atomically to .1
        worker_log.write_text("x" * 150 + "\n")
        stats2 = retention.run_retention(self.cfg)
        self.assertEqual(stats2["jsonl_rotated"], 1)
        self.assertFalse(worker_log.exists())
        self.assertTrue((qlogs / "worker.jsonl.1").is_file())

    def test_sent_retention_preserves_unresolved_and_dedup_after_crash(self):
        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        old_day = (now_dt.date() - timedelta(days=95)).isoformat()
        notif = self.state / "notifications"
        for sub in ("pending", "processing", "sent", "failed"):
            (notif / sub).mkdir(parents=True, exist_ok=True)

        sent_old_cleaner = notif / "sent" / f"cleaner-{old_day}.json"
        sent_old_crit = notif / "sent" / "critical-0123456789abcdef.json"
        pending_old = notif / "pending" / f"cleaner-{old_day}.json"
        failed_old = notif / "failed" / "critical-fedcba9876543210.json"
        for p in (sent_old_cleaner, sent_old_crit, pending_old, failed_old):
            p.write_text("{}")
            os.utime(p, (now_ts - 95 * 86400, now_ts - 95 * 86400))

        # While DISARMED.json exists, critical-* in sent/ is preserved
        disarm = self.state / "DISARMED.json"
        disarm.write_text("{}")
        stats1 = retention.run_retention(self.cfg, now_epoch=now_ts, respect_baseline=False)
        self.assertEqual(stats1["sent_pruned"], 1)  # only cleaner-old
        self.assertFalse(sent_old_cleaner.exists())
        self.assertTrue(sent_old_crit.exists())
        self.assertTrue(pending_old.exists())
        self.assertTrue(failed_old.exists())

        # Even after cleaner-old is purged, enqueue() must NOT re-emit it
        pending_old.unlink()
        self.assertFalse(
            notifications.enqueue(self.cfg, "cleaner", day=old_day, data=notifications.summary())
        )

        # Once DISARMED.json is resolved, old critical-* can be pruned, and receipts prevent re-emit
        disarm.unlink()
        stats2 = retention.run_retention(self.cfg, now_epoch=now_ts, respect_baseline=False)
        self.assertEqual(stats2["sent_pruned"], 1)
        self.assertFalse(sent_old_crit.exists())
        receipts = json.loads((notif / "receipts.json").read_text())
        self.assertIn("critical-0123456789abcdef.json", receipts["critical_names"])

    def test_host_relay_distinct_logging_and_no_idle_noise(self):
        notif = self.state / "notifications"
        # Idle drain -> silent
        out = io.StringIO()
        err = io.StringIO()
        with (
            patch.object(sys, "argv", ["unraid-notify-relay.py", "--spool", str(notif)]),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            relay.main()
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "")

        # With a spooled notice -> distinct host-relay log, no message body leak
        notifications.enqueue(self.cfg, "cleaner", day="2026-12-06", data=notifications.summary())
        out2 = io.StringIO()
        with (
            patch.object(relay, "drain", wraps=relay.drain),
            patch.object(
                subprocess,
                "run",
                return_value=SimpleNamespace(returncode=0, stdout=b"", stderr=b""),
            ),
            redirect_stdout(out2),
        ):
            res = relay.drain(notif, runner=lambda *a, **kw: SimpleNamespace(returncode=0))
        self.assertEqual(res["sent"], 1)
        rec = json.loads(out2.getvalue().strip().splitlines()[0])
        self.assertEqual(rec["component"], "host-relay")
        self.assertEqual(rec["event"], "notification_delivered")
        self.assertNotIn("Torrents supprimés", out2.getvalue())

    def test_ownership_skip_when_non_root(self):
        radarr_logs = self.state / "pim/radarr/logs"
        f = radarr_logs / "active-2020-01-01.jsonl"
        f.write_text("{}\n")
        fake_file_stat = os.stat_result((0o100644, 1, 1, 1, 99999, 100, 10, 0, 0, 0))
        real_fstat = os.fstat
        real_stat = os.stat

        def _fstat_owned(fd):
            st = real_fstat(fd)
            return os.stat_result(
                (
                    st.st_mode,
                    st.st_ino,
                    st.st_dev,
                    st.st_nlink,
                    99,
                    100,
                    st.st_size,
                    st.st_atime,
                    st.st_mtime,
                    st.st_ctime,
                )
            )

        def _stat_other(path, *args, **kwargs):
            if path == f.name:
                return fake_file_stat
            return real_stat(path, *args, **kwargs)

        with (
            patch.object(retention.os, "geteuid", return_value=99),
            patch.object(retention.os, "fstat", side_effect=_fstat_owned),
            patch.object(retention.os, "stat", side_effect=_stat_other),
        ):
            stats = retention.run_retention(self.cfg, respect_baseline=False)
        self.assertEqual(stats["skipped_unsafe"], 1)
        self.assertTrue(f.exists())

    def test_ancestor_symlinks_and_directory_substitution_blocked(self):
        # 1. Ancestor symlink: state/pim -> external directory with expired log
        outside = self.root / "outside_pim"
        (outside / "radarr/logs").mkdir(parents=True)
        outside_log = outside / "radarr/logs/active-2020-01-01.jsonl"
        outside_log.write_text("{}\n")

        import shutil

        shutil.rmtree(self.state / "pim")
        (self.state / "pim").symlink_to(outside)

        stats = retention.run_retention(self.cfg, respect_baseline=False)
        self.assertTrue(outside_log.exists())
        self.assertEqual(stats["logs_pruned"], 0)

        # 2. Ancestor symlink for persist_cleaner_day: state/cleaner -> outside
        outside_cleaner = self.root / "outside_cleaner"
        (outside_cleaner / "reports").mkdir(parents=True)
        shutil.rmtree(self.state / "cleaner")
        (self.state / "cleaner").symlink_to(outside_cleaner)

        daily = notifications.summary()
        with self.assertRaises(ValueError):
            service.persist_cleaner_day(self.cfg, daily, {}, "2026-12-06")
        self.assertFalse((outside_cleaner / "reports/cleaner-2026-12-06.json").exists())

        # 3. Rotation destination symlinked outside state
        self.cfg["retention"]["jsonl_max_bytes"] = 10
        qlogs = self.state / "queue/logs"
        (qlogs / "worker.jsonl").write_text("x" * 50 + "\n")
        victim = self.root / "victim.txt"
        victim.write_text("do-not-overwrite")
        (qlogs / "worker.jsonl.1").symlink_to(victim)
        stats_rot = retention.run_retention(self.cfg, respect_baseline=False)
        self.assertEqual(stats_rot["jsonl_rotated"], 0)
        self.assertEqual(victim.read_text(), "do-not-overwrite")

    def test_upgrade_from_preview12_preserves_expired_history_across_restarts(self):
        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        # Pre-existing preview.12 expired files (no retention_baseline.json yet)
        old_log = self.state / "pim/radarr/logs/active-2024-01-01.jsonl"
        old_report = self.state / "cleaner/reports/cleaner-2024-01-01.json"
        notif = self.state / "notifications"
        (notif / "sent").mkdir(parents=True, exist_ok=True)
        old_sent_cleaner = notif / "sent/cleaner-2024-01-01.json"
        old_sent_crit = notif / "sent/critical-0123456789abcdef.json"
        for p in (old_log, old_report, old_sent_cleaner, old_sent_crit):
            p.write_text("{}\n")
            os.utime(p, (now_ts - 400 * 86400, now_ts - 400 * 86400))

        # First deploy pass: initializes baseline and prunes NOTHING
        stats_init = retention.run_retention(self.cfg, now_epoch=now_ts)
        self.assertTrue(stats_init["initialized"])
        self.assertEqual(stats_init["logs_pruned"], 0)
        self.assertEqual(stats_init["reports_pruned"], 0)
        self.assertEqual(stats_init["sent_pruned"], 0)
        self.assertTrue((self.state / retention.BASELINE_FILE).is_file())

        # Restart / interruption 1 hour later: STILL preserves pre-existing expired history
        stats_restart = retention.run_retention(self.cfg, now_epoch=now_ts + 3600)
        self.assertFalse(stats_restart["initialized"])
        self.assertEqual(stats_restart["logs_pruned"], 0)
        self.assertEqual(stats_restart["reports_pruned"], 0)
        self.assertEqual(stats_restart["sent_pruned"], 0)
        for p in (old_log, old_report, old_sent_cleaner, old_sent_crit):
            self.assertTrue(p.exists())

        # After logs_days (31d): logs pruned, 90d reports/sent still preserved
        stats_31d = retention.run_retention(self.cfg, now_epoch=now_ts + 31 * 86400)
        self.assertEqual(stats_31d["logs_pruned"], 1)
        self.assertEqual(stats_31d["reports_pruned"], 0)
        self.assertEqual(stats_31d["sent_pruned"], 0)
        self.assertFalse(old_log.exists())
        self.assertTrue(old_report.exists())

        # After 91d: reports and sent pruned, receipts preserved
        stats_91d = retention.run_retention(self.cfg, now_epoch=now_ts + 91 * 86400)
        self.assertEqual(stats_91d["reports_pruned"], 1)
        self.assertEqual(stats_91d["sent_pruned"], 2)
        self.assertFalse(old_report.exists())
        self.assertFalse(old_sent_cleaner.exists())
        self.assertFalse(old_sent_crit.exists())

    def test_critical_receipts_over_1000_and_crash_window_before_unlink(self):
        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        notif = self.state / "notifications"
        sent_dir = notif / "sent"
        sent_dir.mkdir(parents=True, exist_ok=True)

        # Create 1005 distinct critical-* receipts aged 95d
        digests = []
        for i in range(1005):
            digest = f"{i:016x}"
            digests.append(digest)
            p = sent_dir / f"critical-{digest}.json"
            p.write_text("{}")
            os.utime(p, (now_ts - 95 * 86400, now_ts - 95 * 86400))

        stats = retention.run_retention(
            self.cfg, now_epoch=now_ts, max_ops=2000, max_scan=2000, respect_baseline=False
        )
        self.assertEqual(stats["sent_pruned"], 1005)
        receipts = json.loads((notif / "receipts.json").read_text())
        self.assertEqual(len(receipts["critical_names"]), 1005)
        self.assertIn(f"critical-{digests[0]}.json", receipts["critical_names"])
        self.assertIn(f"critical-{digests[-1]}.json", receipts["critical_names"])

        # Crash window: receipts.json written durably, crash happens before 2nd unlink completes
        c1 = sent_dir / "critical-aaaaaaaaaaaaaaaa.json"
        c2 = sent_dir / "critical-bbbbbbbbbbbbbbbb.json"
        for p in (c1, c2):
            p.write_text("{}")
            os.utime(p, (now_ts - 95 * 86400, now_ts - 95 * 86400))

        real_unlink = os.unlink
        calls = {"n": 0}

        def _crash_on_second(name, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("SIMULATED_CRASH")
            return real_unlink(name, *args, **kwargs)

        with patch.object(retention.os, "unlink", side_effect=_crash_on_second):
            with self.assertRaises(RuntimeError):
                retention.run_retention(self.cfg, now_epoch=now_ts, respect_baseline=False)

        # Receipts already persisted both keys; remaining file is still in sent/
        # and cleaned on next run
        receipts_after = json.loads((notif / "receipts.json").read_text())
        self.assertIn("critical-aaaaaaaaaaaaaaaa.json", receipts_after["critical_names"])
        self.assertIn("critical-bbbbbbbbbbbbbbbb.json", receipts_after["critical_names"])
        stats_recover = retention.run_retention(self.cfg, now_epoch=now_ts, respect_baseline=False)
        self.assertEqual(stats_recover["sent_pruned"], 1)
        self.assertFalse(c1.exists())
        self.assertFalse(c2.exists())

    def test_bounded_scan_and_resumption_without_starvation(self):
        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        radarr_logs = self.state / "pim/radarr/logs"
        # Populate 400 unknown files + 5 expired logs
        for i in range(400):
            (radarr_logs / f"unknown-{i:04d}.txt").write_text("keep")
        expired = []
        for d in range(1, 6):
            p = radarr_logs / f"active-2020-01-0{d}.jsonl"
            p.write_text("{}\n")
            expired.append(p)

        real_scandir = os.scandir
        yielded = {"count": 0}

        class _CountingScanDir:
            def __init__(self, *args, **kwargs):
                self._it = real_scandir(*args, **kwargs)

            def __iter__(self):
                return self

            def __next__(self):
                item = next(self._it)
                yielded["count"] += 1
                return item

            def close(self):
                return self._it.close()

            def __enter__(self):
                self._it.__enter__()
                return self

            def __exit__(self, *args):
                return self._it.__exit__(*args)

        total_pruned = 0
        with patch.object(retention.os, "scandir", side_effect=_CountingScanDir):
            for _ in range(10):
                stats = retention.run_retention(
                    self.cfg,
                    now_epoch=now_ts,
                    max_ops=50,
                    max_scan=100,
                    respect_baseline=False,
                )
                self.assertLessEqual(stats["entries_scanned"], 100)
                total_pruned += stats["logs_pruned"]
                if total_pruned == 5:
                    break

        self.assertEqual(total_pruned, 5)
        # In-process resumption must not re-read cursor_offset entries on each pass
        self.assertLessEqual(yielded["count"], 405)
        for p in expired:
            self.assertFalse(p.exists())
        # Unknown files remain untouched
        self.assertEqual(len(list(radarr_logs.glob("unknown-*.txt"))), 400)

    def test_migration_window_preserves_preexisting_jsonl_generations_across_restarts(self):
        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        self.cfg["retention"]["jsonl_max_bytes"] = 50
        self.cfg["retention"]["jsonl_max_files"] = 1
        qlogs = self.state / "queue/logs"
        worker_log = qlogs / "worker.jsonl"
        hist_1 = qlogs / "worker.jsonl.1"
        worker_log.write_text("active-over-threshold-" + "a" * 60 + "\n")
        hist_1.write_text("historical-gen-1\n")

        # 1. Init baseline -> nothing rotated or deleted
        stats_init = retention.run_retention(self.cfg, now_epoch=now_ts)
        self.assertTrue(stats_init["initialized"])
        self.assertTrue(worker_log.exists())
        self.assertEqual(hist_1.read_text(), "historical-gen-1\n")

        # 2. +1h: during preservation window, pre-existing .1 is neither moved nor overwritten
        stats_1h = retention.run_retention(self.cfg, now_epoch=now_ts + 3600)
        self.assertEqual(stats_1h["jsonl_rotated"], 0)
        self.assertTrue(worker_log.exists())
        self.assertEqual(hist_1.read_text(), "historical-gen-1\n")
        self.assertFalse((qlogs / "worker.jsonl.2").exists())
        self.assertEqual(stats_1h["logs_pruned"], 0)

        # 3. Simulate restart during preservation window: still untouched
        retention.reset_scanners()
        stats_2h = retention.run_retention(self.cfg, now_epoch=now_ts + 7200)
        self.assertEqual(stats_2h["jsonl_rotated"], 0)
        self.assertTrue(worker_log.exists())
        self.assertEqual(hist_1.read_text(), "historical-gen-1\n")
        self.assertEqual(stats_2h["logs_pruned"], 0)

        # 4. After logs_days (31d): with jsonl_max_files=1 and .1 occupied, single-rename refuses
        # (NO_FREE_GENERATION) and queue/logs purge is suspended without proven exclusivity,
        # so historical .1 is preserved; raising jsonl_max_files=2
        # rotates active to .2 without touching .1.
        os.utime(worker_log, (now_ts + 25 * 86400, now_ts + 25 * 86400))
        stats_31d = retention.run_retention(self.cfg, now_epoch=now_ts + 31 * 86400)
        self.assertEqual(stats_31d["jsonl_rotated"], 0)
        self.assertEqual(stats_31d["logs_pruned"], 0)
        self.assertIn("worker.jsonl:NO_FREE_GENERATION", stats_31d["rotation_diagnostics"])
        self.assertTrue(worker_log.exists())
        self.assertEqual(hist_1.read_text(), "historical-gen-1\n")

        self.cfg["retention"]["jsonl_max_files"] = 2
        stats_31d_max2 = retention.run_retention(self.cfg, now_epoch=now_ts + 31 * 86400)
        self.assertEqual(stats_31d_max2["jsonl_rotated"], 1)
        self.assertFalse(worker_log.exists())
        self.assertEqual(hist_1.read_text(), "historical-gen-1\n")
        self.assertEqual(
            (qlogs / "worker.jsonl.2").read_text(), "active-over-threshold-" + "a" * 60 + "\n"
        )

    def test_durable_json_at_does_not_truncate_preexisting_hardlinked_new_file(self):
        victim = self.state / "victim.txt"
        victim.write_text("preserve-hardlinked-content")
        os.link(victim, self.state / "target.json.new")

        state_fd = os.open(self.state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            retention.durable_json_at(state_fd, "target.json", {"ok": True})
        finally:
            os.close(state_fd)

        self.assertEqual(victim.read_text(), "preserve-hardlinked-content")
        self.assertEqual(json.loads((self.state / "target.json").read_text()), {"ok": True})

    def test_uncertain_receipts_fails_closed_for_retention_and_enqueue(self):
        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        old_day = (now_dt.date() - timedelta(days=95)).isoformat()
        notif = self.state / "notifications"
        sent_dir = notif / "sent"
        sent_dir.mkdir(parents=True, exist_ok=True)
        sent_file = sent_dir / f"cleaner-{old_day}.json"
        sent_file.write_text("{}")

        receipts_path = notif / "receipts.json"
        for bad_payload in ("[]", '{"schema": 99}', "{corrupt"):
            receipts_path.write_text(bad_payload)
            self.assertFalse(
                notifications.enqueue(
                    self.cfg, "cleaner", day=old_day, data=notifications.summary()
                )
            )
            stats = retention.run_retention(self.cfg, now_epoch=now_ts, respect_baseline=False)
            self.assertEqual(stats["sent_pruned"], 0)
            self.assertGreaterEqual(stats["skipped_unsafe"], 1)
            self.assertTrue(sent_file.exists())
            self.assertEqual(receipts_path.read_text(), bad_payload)

        # Symlink (including broken symlink) also fails closed
        receipts_path.unlink()
        receipts_path.symlink_to(self.root / "missing-receipts.json")
        self.assertFalse(
            notifications.enqueue(self.cfg, "cleaner", day=old_day, data=notifications.summary())
        )
        stats_sym = retention.run_retention(self.cfg, now_epoch=now_ts, respect_baseline=False)
        self.assertEqual(stats_sym["sent_pruned"], 0)
        self.assertTrue(sent_file.exists())

    def test_rotation_prevalidates_chain_aborts_without_mutation(self):
        self.cfg["retention"]["jsonl_max_bytes"] = 50
        self.cfg["retention"]["jsonl_max_files"] = 3
        qlogs = self.state / "queue/logs"
        base = qlogs / "worker.jsonl"
        gen1 = qlogs / "worker.jsonl.1"
        gen2 = qlogs / "worker.jsonl.2"
        victim = self.root / "victim.txt"
        victim.write_text("victim-untouched")

        # 1. .2 is a symlink -> abort without moving .1 or overwriting .1
        base.write_text("active-" + "x" * 60)
        gen1.write_text("gen1-content")
        gen2.symlink_to(victim)
        stats = retention.run_retention(self.cfg, respect_baseline=False)
        self.assertEqual(stats["jsonl_rotated"], 0)
        self.assertEqual(base.read_text(), "active-" + "x" * 60)
        self.assertEqual(gen1.read_text(), "gen1-content")
        self.assertTrue(gen2.is_symlink())
        self.assertEqual(victim.read_text(), "victim-untouched")

        # 2. .2 is a directory (non-regular) -> abort without mutation
        gen2.unlink()
        gen2.mkdir()
        stats_dir = retention.run_retention(self.cfg, respect_baseline=False)
        self.assertEqual(stats_dir["jsonl_rotated"], 0)
        self.assertEqual(base.read_text(), "active-" + "x" * 60)
        self.assertEqual(gen1.read_text(), "gen1-content")
        self.assertTrue(gen2.is_dir())

        # 3. .2 is a hardlink (st_nlink > 1) -> abort without mutation
        gen2.rmdir()
        os.link(victim, gen2)
        stats_hl = retention.run_retention(self.cfg, respect_baseline=False)
        self.assertEqual(stats_hl["jsonl_rotated"], 0)
        self.assertEqual(base.read_text(), "active-" + "x" * 60)
        self.assertEqual(gen1.read_text(), "gen1-content")
        self.assertEqual(victim.read_text(), "victim-untouched")

        # 4. Wrong owner on .2 when non-root -> abort without mutation
        gen2.unlink()
        gen2.write_text("gen2-content")
        real_stat = os.stat

        def _foreign_gen2_stat(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            if path == "worker.jsonl.2":
                return os.stat_result(
                    (
                        st.st_mode,
                        st.st_ino,
                        st.st_dev,
                        st.st_nlink,
                        st.st_uid + 1000,
                        st.st_gid,
                        st.st_size,
                        st.st_atime,
                        st.st_mtime,
                        st.st_ctime,
                    )
                )
            return st

        with (
            patch.object(retention.os, "geteuid", return_value=1000),
            patch.object(retention.os, "stat", side_effect=_foreign_gen2_stat),
        ):
            stats_own = retention.run_retention(self.cfg, respect_baseline=False)
        self.assertEqual(stats_own["jsonl_rotated"], 0)
        self.assertEqual(base.read_text(), "active-" + "x" * 60)
        self.assertEqual(gen1.read_text(), "gen1-content")
        self.assertEqual(gen2.read_text(), "gen2-content")

        # 5. Conflict on atomic no-replace rename (FileExistsError) -> abort without overwriting
        with patch.object(
            retention, "_rename_noreplace_at", side_effect=FileExistsError("conflict")
        ):
            stats_conflict = retention.run_retention(self.cfg, respect_baseline=False)
        self.assertEqual(stats_conflict["jsonl_rotated"], 0)
        self.assertEqual(base.read_text(), "active-" + "x" * 60)
        self.assertEqual(gen1.read_text(), "gen1-content")
        self.assertEqual(gen2.read_text(), "gen2-content")

    def test_rotation_ignores_distant_inherited_suffixes_without_scanning(self):
        self.cfg["retention"]["jsonl_max_bytes"] = 50
        self.cfg["retention"]["jsonl_max_files"] = 2
        qlogs = self.state / "queue/logs"
        base = qlogs / "worker.jsonl"
        gen1 = qlogs / "worker.jsonl.1"
        distant = qlogs / "worker.jsonl.999999"
        base.write_text("active-" + "x" * 60)
        gen1.write_text("gen1-content")
        distant.write_text("inherited-distant-archive")

        qlog_fd = os.open(qlogs, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        probed_names: list[str] = []
        real_validate = retention._validate_rotation_slot

        def _track_validate(fd: int, name: str):
            probed_names.append(name)
            return real_validate(fd, name)

        try:
            with patch.object(retention, "_validate_rotation_slot", side_effect=_track_validate):
                rot = retention._rotate_jsonl_at(qlog_fd, "worker.jsonl", 50, 2, allow_unlink=True)
        finally:
            os.close(qlog_fd)

        self.assertNotIn("worker.jsonl.999999", probed_names)

        self.assertEqual(rot, 1)
        self.assertFalse(base.exists())
        self.assertEqual(gen1.read_text(), "gen1-content")
        self.assertEqual((qlogs / "worker.jsonl.2").read_text(), "active-" + "x" * 60)
        self.assertEqual(distant.read_text(), "inherited-distant-archive")

        # Public run_retention after preservation window expires
        # must also leave out-of-chain .999999 untouched
        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        retention.run_retention(self.cfg, now_epoch=now_ts)
        future_ts = now_ts + 31 * 86400
        # Fresh .1, .2, and .999999 after window -> nothing pruned
        for p in (gen1, qlogs / "worker.jsonl.2", distant):
            os.utime(p, (future_ts, future_ts))
        stats_after_fresh = retention.run_retention(self.cfg, now_epoch=future_ts)
        self.assertEqual(stats_after_fresh["logs_pruned"], 0)
        self.assertEqual(distant.read_text(), "inherited-distant-archive")
        # Even old .999999 after window is left untouched as inherited archive
        os.utime(distant, (now_ts - 40 * 86400, now_ts - 40 * 86400))
        stats_after_old = retention.run_retention(self.cfg, now_epoch=future_ts)
        self.assertEqual(stats_after_old["logs_pruned"], 0)
        self.assertEqual(distant.read_text(), "inherited-distant-archive")

    def test_single_rename_failure_preserves_bytes_without_rollback_or_state(self):
        self.cfg["retention"]["jsonl_max_bytes"] = 50
        self.cfg["retention"]["jsonl_max_files"] = 3
        qlogs = self.state / "queue/logs"
        base = qlogs / "worker.jsonl"
        gen1 = qlogs / "worker.jsonl.1"
        gen2 = qlogs / "worker.jsonl.2"

        expected = {
            base: "active-" + "x" * 60,
            gen1: "gen1-content",
            gen2: "gen2-content",
        }
        for path, content in expected.items():
            path.write_text(content)

        with patch.object(
            retention,
            "_rename_noreplace_at",
            side_effect=OSError(errno.EIO, "injected I/O failure"),
        ):
            stats = retention.run_retention(self.cfg, respect_baseline=False)

        self.assertEqual(stats["jsonl_rotated"], 0)
        self.assertIn(
            "worker.jsonl:ROTATE_FAILED:5:injected I/O failure", stats["rotation_diagnostics"]
        )
        for path, content in expected.items():
            self.assertTrue(path.exists())
            self.assertEqual(path.read_text(), content)
        leftovers = [
            p.name for p in qlogs.iterdir() if "rotate-stash" in p.name or "rotate-state" in p.name
        ]
        self.assertEqual(leftovers, [])

        # Once atomic rename is healthy again, single rename moves base -> .3 without touching .1/.2
        stats_ok = retention.run_retention(self.cfg, respect_baseline=False)
        self.assertEqual(stats_ok["jsonl_rotated"], 1)
        self.assertFalse(base.exists())
        self.assertEqual(gen1.read_text(), expected[gen1])
        self.assertEqual(gen2.read_text(), expected[gen2])
        self.assertEqual((qlogs / "worker.jsonl.3").read_text(), expected[base])
        self.assertEqual(
            [
                p.name
                for p in qlogs.iterdir()
                if "rotate-stash" in p.name or "rotate-state" in p.name
            ],
            [],
        )

    def test_bounded_scan_across_restart_large_dir_and_distant_suffix(self):
        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        qlogs = self.state / "queue/logs"
        self.cfg["retention"]["jsonl_max_files"] = 2

        for i in range(350):
            p = qlogs / f"unknown-{i:04d}.tmp"
            p.write_text("keep")
        distant = qlogs / "worker.jsonl.500000"
        distant.write_text("distant")
        os.utime(distant, (now_ts - 40 * 86400, now_ts - 40 * 86400))
        expired_in_chain = qlogs / "worker.jsonl.2"
        expired_in_chain.write_text("expired-in-chain")
        os.utime(expired_in_chain, (now_ts - 40 * 86400, now_ts - 40 * 86400))

        retention.run_retention(self.cfg, now_epoch=now_ts)
        baseline_path = self.state / retention.BASELINE_FILE
        baseline = json.loads(baseline_path.read_text())
        baseline["cursors"] = {"queue/logs": 220}
        baseline_path.write_text(json.dumps(baseline))

        retention.reset_scanners()
        for turn in range(15):
            stats = retention.run_retention(
                self.cfg,
                now_epoch=now_ts + 40 * 86400,
                max_ops=50,
                max_scan=50,
                respect_baseline=False,
            )
            self.assertLessEqual(stats["entries_scanned"], 50, f"turn {turn} exceeded max_scan")
            # Without proven exclusivity, queue/logs purge never unlinks even expired_in_chain
            self.assertEqual(stats["logs_pruned"], 0)

        self.assertTrue(expired_in_chain.exists())
        self.assertTrue(distant.exists())
        self.assertTrue((qlogs / "unknown-0000.tmp").exists())

    def test_rotation_eexist_collision_preserves_active_and_destination_byte_for_byte(self):
        self.cfg["retention"]["jsonl_max_bytes"] = 50
        self.cfg["retention"]["jsonl_max_files"] = 3
        qlogs = self.state / "queue/logs"
        base = qlogs / "worker.jsonl"
        gen1 = qlogs / "worker.jsonl.1"
        gen2 = qlogs / "worker.jsonl.2"

        base_bytes = b"active-" + b"x" * 60
        gen1_bytes = b"gen1-original"
        concurrent_bytes = b"concurrent-writer-gen2-bytes"
        base.write_bytes(base_bytes)
        gen1.write_bytes(gen1_bytes)

        real_rename = retention._rename_noreplace_at

        def _concurrent_writer_creates_gen2(dir_fd, src, dst, dst_dir_fd=None):
            if src == "worker.jsonl" and dst == "worker.jsonl.2":
                gen2.write_bytes(concurrent_bytes)
            return real_rename(dir_fd, src, dst, dst_dir_fd)

        with patch.object(
            retention, "_rename_noreplace_at", side_effect=_concurrent_writer_creates_gen2
        ):
            stats = retention.run_retention(self.cfg, respect_baseline=False)

        self.assertEqual(stats["jsonl_rotated"], 0)
        self.assertIn("worker.jsonl:ROTATE_DST_COLLISION:2", stats["rotation_diagnostics"])
        self.assertEqual(base.read_bytes(), base_bytes)
        self.assertEqual(gen1.read_bytes(), gen1_bytes)
        self.assertEqual(gen2.read_bytes(), concurrent_bytes)

    def test_refused_rotation_excludes_chain_from_purge_after_expiration(self):
        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        future_ts = now_ts + 31 * 86400
        self.cfg["retention"]["jsonl_max_bytes"] = 50
        self.cfg["retention"]["jsonl_max_files"] = 3

        qlogs = self.state / "queue/logs"
        qlogs.chmod(0o700)
        base = qlogs / "worker.jsonl"
        gen1 = qlogs / "worker.jsonl.1"
        gen2 = qlogs / "worker.jsonl.2"
        victim = self.state / "victim.txt"
        victim.write_text("victim-untouched")

        base.write_text("active-" + "x" * 60)
        gen1.write_text("expired-gen1")
        expired_ts = now_ts - 40 * 86400
        os.utime(gen1, (expired_ts, expired_ts))
        os.symlink(victim, gen2)

        late1 = qlogs / "late-crossseed.jsonl.1"
        late1.write_text("expired-late1")
        os.utime(late1, (expired_ts, expired_ts))

        # run_retention never purges queue/logs without proven exclusivity
        stats = retention.run_retention(self.cfg, now_epoch=future_ts, respect_baseline=False)
        self.assertEqual(stats["jsonl_rotated"], 0)
        self.assertEqual(stats["logs_pruned"], 0)
        self.assertTrue(gen1.exists())
        self.assertTrue(late1.exists())
        self.assertTrue(gen2.is_symlink())

        # Separate purge is also systematically inoperative in V2
        # without verifiable writer lock provenance.
        lock_path = self.state / "queue/logs.lock"
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        qlog_fd = os.open(qlogs, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            diags: list[str] = []
            pruned, refused = retention.purge_worker_generations_at(
                qlog_fd,
                3,
                30,
                now_epoch=future_ts,
                lock_fd=lock_fd,
                all_writers_locked=True,
                refused_bases={"worker.jsonl"},
                diagnostics=diags,
                allow_unlink=True,
            )
            self.assertEqual((pruned, refused), (0, True))
            self.assertIn("queue/logs:PURGE_REFUSED_NO_PROVEN_EXCLUSIVITY", diags)
            self.assertTrue(gen1.exists())
            self.assertTrue(late1.exists())
        finally:
            os.close(qlog_fd)
            os.close(lock_fd)

    def test_atomic_noreplace_never_creates_hardlink_and_handles_interruption_before_and_after(
        self,
    ):
        self.cfg["retention"]["jsonl_max_bytes"] = 50
        self.cfg["retention"]["jsonl_max_files"] = 3
        qlogs = self.state / "queue/logs"
        base = qlogs / "worker.jsonl"
        gen1 = qlogs / "worker.jsonl.1"
        gen2 = qlogs / "worker.jsonl.2"

        # 1. Preservation window (allow_unlink=False): single atomic move, never st_nlink=2
        base.write_text("pres-" + "a" * 60 + "\n")
        qlog_fd = os.open(qlogs, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with patch.object(retention.os, "link", side_effect=AssertionError("must not os.link")):
                rot, refused = retention._rotate_jsonl_at_status(
                    qlog_fd, "worker.jsonl", 50, 3, allow_unlink=False
                )
        finally:
            os.close(qlog_fd)
        self.assertEqual((rot, refused), (1, False))
        self.assertFalse(base.exists())
        self.assertEqual(gen1.read_text(), "pres-" + "a" * 60 + "\n")
        self.assertEqual(os.stat(gen1).st_nlink, 1)

        # 2. Interruption BEFORE the unique _rename_noreplace_at: active + existing preserved
        base.write_text("before-crash-" + "b" * 60 + "\n")
        with patch.object(
            retention, "_rename_noreplace_at", side_effect=RuntimeError("crash before rename")
        ):
            with self.assertRaises(RuntimeError):
                retention.run_retention(self.cfg, respect_baseline=False)
        self.assertTrue(base.exists())
        self.assertEqual(gen1.read_text(), "pres-" + "a" * 60 + "\n")
        # Active writer appends more data before restart
        with base.open("a", encoding="utf-8") as fh:
            fh.write("writer-appended\n")

        # 3. Interruption AFTER the unique _rename_noreplace_at (before fsync(dir_fd)):
        # active is durably at .2; active writer creates new active; next run rotates to .3
        real_fsync = os.fsync
        fsync_calls = 0

        def _crash_after_rename(fd):
            nonlocal fsync_calls
            fsync_calls += 1
            if fsync_calls == 1:
                raise RuntimeError("crash after single rename before dir fsync")
            return real_fsync(fd)

        with patch.object(retention.os, "fsync", side_effect=_crash_after_rename):
            with self.assertRaises(RuntimeError):
                retention.run_retention(self.cfg, respect_baseline=False)

        self.assertFalse(base.exists())
        self.assertEqual(gen2.read_text(), "before-crash-" + "b" * 60 + "\nwriter-appended\n")

        # Active writer creates a new worker.jsonl
        base.write_text("new-active-" + "c" * 60 + "\n")
        stats_next = retention.run_retention(self.cfg, respect_baseline=False)
        self.assertEqual(stats_next["jsonl_rotated"], 1)
        self.assertFalse(base.exists())
        self.assertEqual(gen1.read_text(), "pres-" + "a" * 60 + "\n")
        self.assertEqual(gen2.read_text(), "before-crash-" + "b" * 60 + "\nwriter-appended\n")
        self.assertEqual((qlogs / "worker.jsonl.3").read_text(), "new-active-" + "c" * 60 + "\n")
        self.assertEqual(
            [
                p.name
                for p in qlogs.iterdir()
                if "rotate-stash" in p.name or "rotate-state" in p.name
            ],
            [],
        )

    def test_atomic_primitive_unavailable_refuses_without_purge_or_fallback_and_reports_diagnostic(
        self,
    ):
        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        future_ts = now_ts + 40 * 86400
        self.cfg["retention"]["jsonl_max_bytes"] = 50
        self.cfg["retention"]["jsonl_max_files"] = 2

        qlogs = self.state / "queue/logs"
        base = qlogs / "worker.jsonl"
        gen1 = qlogs / "worker.jsonl.1"
        base.write_text("active-" + "z" * 60 + "\n")
        gen1.write_text("expired-gen1\n")
        os.utime(gen1, (now_ts - 40 * 86400, now_ts - 40 * 86400))

        with (
            patch.object(
                retention,
                "_rename_noreplace_at",
                side_effect=retention.AtomicRenameUnsupportedError(
                    errno.ENOSYS, "Function not implemented"
                ),
            ),
            patch.object(
                retention.os, "link", side_effect=AssertionError("must never fallback to os.link")
            ),
            patch.object(
                retention.os,
                "rename",
                side_effect=AssertionError("must never fallback to os.rename"),
            ),
            patch.object(
                retention.os,
                "replace",
                side_effect=AssertionError("must never fallback to os.replace"),
            ),
        ):
            stats = retention.run_retention(self.cfg, now_epoch=future_ts, respect_baseline=False)

        self.assertEqual(stats["jsonl_rotated"], 0)
        self.assertEqual(stats["logs_pruned"], 0)
        self.assertTrue(base.exists())
        self.assertTrue(gen1.exists())
        self.assertTrue(any("Function not implemented" in d for d in stats["rotation_diagnostics"]))

    def test_foreign_hardlink_symlink_and_eexist_refused_without_purge_via_run_retention(self):
        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        future_ts = now_ts + 40 * 86400
        self.cfg["retention"]["jsonl_max_bytes"] = 50
        self.cfg["retention"]["jsonl_max_files"] = 2

        qlogs = self.state / "queue/logs"
        base = qlogs / "worker.jsonl"
        gen1 = qlogs / "worker.jsonl.1"
        victim = self.state / "victim-hl.txt"
        victim.write_text("foreign-victim-" + "v" * 60 + "\n")

        # Foreign hardlink on base -> refused without purge
        os.link(victim, base)
        gen1.write_text("expired-gen1\n")
        os.utime(gen1, (now_ts - 40 * 86400, now_ts - 40 * 86400))
        stats_hl = retention.run_retention(self.cfg, now_epoch=future_ts, respect_baseline=False)
        self.assertEqual(stats_hl["jsonl_rotated"], 0)
        self.assertEqual(stats_hl["logs_pruned"], 0)
        self.assertTrue(gen1.exists())
        self.assertEqual(victim.read_text(), "foreign-victim-" + "v" * 60 + "\n")

        # Symlink on base -> refused without purge
        base.unlink()
        base.symlink_to(victim)
        stats_sym = retention.run_retention(self.cfg, now_epoch=future_ts, respect_baseline=False)
        self.assertEqual(stats_sym["jsonl_rotated"], 0)
        self.assertEqual(stats_sym["logs_pruned"], 0)
        self.assertTrue(gen1.exists())

        # Real EEXIST protection via _rename_noreplace_at
        base.unlink()
        base.write_text("active-" + "w" * 60 + "\n")
        qlog_fd = os.open(qlogs, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with self.assertRaises(FileExistsError):
                retention._rename_noreplace_at(qlog_fd, "worker.jsonl", "worker.jsonl.1")
        finally:
            os.close(qlog_fd)
        self.assertEqual(base.read_text(), "active-" + "w" * 60 + "\n")
        self.assertEqual(gen1.read_text(), "expired-gen1\n")

    def test_probe_atomic_noreplace_support_on_disposable_dir_and_cli(self):
        res = retention.probe_atomic_noreplace_support(self.state)
        self.assertTrue(res["supported"], res)
        self.assertEqual(res["diagnostic"], "OK")
        self.assertEqual(list(self.state.glob(".seedrelay-fs-probe.*")), [])

        cfg_path = self.root / "probe-config.json"
        cfg_path.write_text(json.dumps(self.cfg))
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with (
            patch.object(sys, "argv", ["service.py", "probe-fs", "--config", str(cfg_path)]),
            patch.object(service, "verify_image"),
            redirect_stdout(out_buf),
            redirect_stderr(err_buf),
        ):
            service.main()
        self.assertEqual(err_buf.getvalue(), "")
        parsed = json.loads(out_buf.getvalue().strip())
        self.assertTrue(parsed["supported"], parsed)
        self.assertEqual(parsed["diagnostic"], "OK")
        self.assertTrue((self.state / "queue/logs").is_dir())
        self.assertEqual(list((self.state / "queue/logs").glob(".seedrelay-fs-probe.*")), [])

        # Symlink on queue/logs must fail closed (probe-fs targets queue/logs, not state)
        (self.state / "queue/logs").rmdir()
        outside = self.root / "outside-logs"
        outside.mkdir()
        (self.state / "queue/logs").symlink_to(outside)
        out_buf2 = io.StringIO()
        err_buf2 = io.StringIO()
        with (
            patch.object(sys, "argv", ["service.py", "probe-fs", "--config", str(cfg_path)]),
            patch.object(service, "verify_image"),
            redirect_stdout(out_buf2),
            redirect_stderr(err_buf2),
            self.assertRaises(SystemExit) as cm,
        ):
            service.main()
        self.assertEqual(cm.exception.code, 1)
        parsed2 = json.loads(out_buf2.getvalue().strip())
        self.assertFalse(parsed2["supported"])
        self.assertEqual(parsed2["diagnostic"], "UNSAFE_SUBPATH")

    def test_legacy_rotate_state_and_stash_preserved_and_diagnosed_without_blocking_other_base(
        self,
    ):
        qlogs = self.state / "queue/logs"
        qlogs.mkdir(parents=True, exist_ok=True)
        self.cfg["retention"]["jsonl_max_bytes"] = 20
        self.cfg["retention"]["jsonl_max_files"] = 3

        base = qlogs / "worker.jsonl"
        gen1 = qlogs / "worker.jsonl.1"
        legacy_state = qlogs / ".worker.jsonl.rotate-state.json"
        legacy_stash = qlogs / ".worker.jsonl.rotate-stash.99999.deadbeef1234"
        late = qlogs / "late-crossseed.jsonl"

        base.write_text("active-worker-" + "a" * 30 + "\n")
        gen1.write_text("gen1-bytes\n")
        legacy_stash.write_text("legacy-stash-bytes\n")
        late.write_text("active-late-" + "b" * 30 + "\n")

        for state_payload in ('{"schema":1,"base":"worker.jsonl"}', "{corrupt-json"):
            legacy_state.write_text(state_payload)
            stats = retention.run_retention(self.cfg, respect_baseline=False)
            self.assertIn("worker.jsonl:LEGACY_ROTATE_STATE_PRESENT", stats["rotation_diagnostics"])
            self.assertTrue(legacy_state.exists())
            self.assertEqual(legacy_state.read_text(), state_payload)
            self.assertTrue(legacy_stash.exists())
            self.assertEqual(legacy_stash.read_text(), "legacy-stash-bytes\n")
            self.assertTrue(base.exists())
            self.assertEqual(gen1.read_text(), "gen1-bytes\n")
            if late.exists():
                self.assertEqual(stats["jsonl_rotated"], 1)
                self.assertTrue((qlogs / "late-crossseed.jsonl.1").exists())

        # Symlink on legacy_state is also refused and preserved
        legacy_state.unlink()
        target = self.root / "outside-state.json"
        target.write_text("outside")
        legacy_state.symlink_to(target)
        stats_sym = retention.run_retention(self.cfg, respect_baseline=False)
        self.assertEqual(stats_sym["jsonl_rotated"], 0)
        self.assertIn("worker.jsonl:UNSAFE_ROTATE_STATE", stats_sym["rotation_diagnostics"])
        self.assertTrue(legacy_state.is_symlink())
        self.assertEqual(target.read_text(), "outside")

    def test_isolated_legacy_stash_and_incomplete_bounded_scan_refuse_and_preserve_bytes(self):
        qlogs = self.state / "queue/logs"
        qlogs.mkdir(parents=True, exist_ok=True)
        self.cfg["retention"]["jsonl_max_bytes"] = 20
        self.cfg["retention"]["jsonl_max_files"] = 3

        base = qlogs / "worker.jsonl"
        gen1 = qlogs / "worker.jsonl.1"
        isolated_stash = qlogs / ".worker.jsonl.rotate-stash.99999.deadbeef1234"
        late = qlogs / "late-crossseed.jsonl"

        base_bytes = b"active-worker-" + b"a" * 30 + b"\n"
        gen1_bytes = b"gen1-bytes\n"
        stash_bytes = b"isolated-stash-bytes\n"
        late_bytes = b"active-late-" + b"b" * 30 + b"\n"

        base.write_bytes(base_bytes)
        gen1.write_bytes(gen1_bytes)
        isolated_stash.write_bytes(stash_bytes)

        def _snapshot(directory: Path) -> dict[str, bytes]:
            return {
                p.name: (p.read_bytes() if not p.is_symlink() else os.readlink(p).encode())
                for p in sorted(directory.iterdir(), key=lambda item: item.name)
            }

        before_snap = _snapshot(qlogs)
        qlog_fd = os.open(qlogs, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # 1. Isolated stash (no .rotate-state.json) + oversized active log
            #    -> refused & diagnosed
            diags: list[str] = []
            rot, refused = retention._rotate_jsonl_at_status(
                qlog_fd, "worker.jsonl", 20, 3, diagnostics=diags
            )
            self.assertEqual((rot, refused), (0, True))
            self.assertIn("worker.jsonl:LEGACY_ROTATE_STASH_PRESENT", diags)
            self.assertEqual(_snapshot(qlogs), before_snap)

            # 2. Bounded scan incomplete (directory has more entries than max_scan)
            #    -> refused & diagnosed
            isolated_stash.unlink()
            for idx in range(5):
                (qlogs / f"noise-{idx}.txt").write_bytes(f"noise-{idx}\n".encode())
            before_bounded_snap = _snapshot(qlogs)
            diags_bounded: list[str] = []
            rot_b, refused_b = retention._rotate_jsonl_at_status(
                qlog_fd, "worker.jsonl", 20, 3, max_scan=4, diagnostics=diags_bounded
            )
            self.assertEqual((rot_b, refused_b), (0, True))
            self.assertIn("worker.jsonl:ROTATE_STASH_SCAN_INCOMPLETE", diags_bounded)
            self.assertEqual(_snapshot(qlogs), before_bounded_snap)
            for idx in range(5):
                (qlogs / f"noise-{idx}.txt").unlink()

            # 3. Unsafe isolated stash (symlink) -> refused & diagnosed, symlink & target preserved
            outside = self.root / "outside-stash.bin"
            outside.write_bytes(b"outside-stash-target\n")
            isolated_stash.symlink_to(outside)
            before_sym_snap = _snapshot(qlogs)
            diags_sym: list[str] = []
            rot_s, refused_s = retention._rotate_jsonl_at_status(
                qlog_fd, "worker.jsonl", 20, 3, diagnostics=diags_sym
            )
            self.assertEqual((rot_s, refused_s), (0, True))
            self.assertIn("worker.jsonl:UNSAFE_ROTATE_STASH", diags_sym)
            self.assertEqual(_snapshot(qlogs), before_sym_snap)
            self.assertEqual(outside.read_bytes(), b"outside-stash-target\n")
        finally:
            os.close(qlog_fd)

        # 4. Via run_retention: isolated stash blocks worker.jsonl
        #    without blocking late-crossseed.jsonl
        isolated_stash.unlink()
        isolated_stash.write_bytes(stash_bytes)
        late.write_bytes(late_bytes)
        stats = retention.run_retention(self.cfg, respect_baseline=False)
        self.assertEqual(stats["jsonl_rotated"], 1)
        self.assertIn("worker.jsonl:LEGACY_ROTATE_STASH_PRESENT", stats["rotation_diagnostics"])
        self.assertEqual(base.read_bytes(), base_bytes)
        self.assertEqual(gen1.read_bytes(), gen1_bytes)
        self.assertEqual(isolated_stash.read_bytes(), stash_bytes)
        self.assertFalse(late.exists())
        self.assertEqual((qlogs / "late-crossseed.jsonl.1").read_bytes(), late_bytes)

    def test_generation_full_refuses_cleanly_and_respects_max_rotation_files_bound(self):
        qlogs = self.state / "queue/logs"
        qlogs.mkdir(parents=True, exist_ok=True)
        self.cfg["retention"]["jsonl_max_bytes"] = 20
        self.cfg["retention"]["jsonl_max_files"] = 3

        base = qlogs / "worker.jsonl"
        base_bytes = b"active-full-" + b"x" * 30 + b"\n"
        base.write_bytes(base_bytes)
        for idx in range(1, 4):
            (qlogs / f"worker.jsonl.{idx}").write_bytes(f"gen-{idx}-bytes\n".encode())

        stats = retention.run_retention(self.cfg, respect_baseline=False)
        self.assertEqual(stats["jsonl_rotated"], 0)
        self.assertEqual(stats["logs_pruned"], 0)
        self.assertIn("worker.jsonl:NO_FREE_GENERATION", stats["rotation_diagnostics"])
        self.assertEqual(base.read_bytes(), base_bytes)
        for idx in range(1, 4):
            self.assertEqual(
                (qlogs / f"worker.jsonl.{idx}").read_bytes(), f"gen-{idx}-bytes\n".encode()
            )
        self.assertFalse((qlogs / "worker.jsonl.4").exists())

        # Even if jsonl_max_files > MAX_ROTATION_FILES (50), rotation is strictly bounded at 50
        self.cfg["retention"]["jsonl_max_files"] = 100
        for idx in range(4, retention.MAX_ROTATION_FILES + 1):
            (qlogs / f"worker.jsonl.{idx}").write_bytes(f"gen-{idx}\n".encode())
        stats_cap = retention.run_retention(self.cfg, respect_baseline=False)
        self.assertEqual(stats_cap["jsonl_rotated"], 0)
        self.assertIn("worker.jsonl:NO_FREE_GENERATION", stats_cap["rotation_diagnostics"])
        self.assertFalse((qlogs / f"worker.jsonl.{retention.MAX_ROTATION_FILES + 1}").exists())

    def test_run_retention_shares_max_scan_budget_with_stash_inspection(self):
        qlogs = self.state / "queue/logs"
        qlogs.mkdir(parents=True, exist_ok=True)
        self.cfg["retention"]["jsonl_max_bytes"] = 20
        self.cfg["retention"]["jsonl_max_files"] = 3

        worker = qlogs / "worker.jsonl"
        worker_bytes = b"worker-oversized-" + b"w" * 30 + b"\n"
        worker.write_bytes(worker_bytes)

        late = qlogs / "late-crossseed.jsonl"
        late_bytes = b"late-oversized-" + b"l" * 30 + b"\n"
        late.write_bytes(late_bytes)

        for idx in range(10):
            (qlogs / f"witness-{idx:02d}.txt").write_bytes(f"witness-{idx}\n".encode())

        # 1. max_scan=0: cannot inspect stash directory -> refuses rotation without scanning entries
        stats_zero = retention.run_retention(self.cfg, max_scan=0, respect_baseline=False)
        self.assertEqual(stats_zero["jsonl_rotated"], 0)
        self.assertEqual(stats_zero["entries_scanned"], 0)
        self.assertIn(
            "worker.jsonl:ROTATE_STASH_SCAN_INCOMPLETE", stats_zero["rotation_diagnostics"]
        )
        self.assertIn(
            "late-crossseed.jsonl:ROTATE_STASH_SCAN_INCOMPLETE", stats_zero["rotation_diagnostics"]
        )
        self.assertEqual(worker.read_bytes(), worker_bytes)
        self.assertEqual(late.read_bytes(), late_bytes)
        self.assertFalse((qlogs / "worker.jsonl.1").exists())
        self.assertFalse((qlogs / "late-crossseed.jsonl.1").exists())

        # 2. Small shared budget: enough for first base (12 entries + EOF = 13),
        #    not enough for second base (12 entries remain; total needed for both
        #    would be 24, so max_scan=16 allows worker only).
        stats_small = retention.run_retention(self.cfg, max_scan=16, respect_baseline=False)
        self.assertEqual(stats_small["jsonl_rotated"], 1)
        self.assertLessEqual(stats_small["entries_scanned"], 16)
        self.assertGreaterEqual(stats_small["entries_scanned"], 12)
        self.assertNotIn(
            "worker.jsonl:ROTATE_STASH_SCAN_INCOMPLETE", stats_small["rotation_diagnostics"]
        )
        self.assertIn(
            "late-crossseed.jsonl:ROTATE_STASH_SCAN_INCOMPLETE", stats_small["rotation_diagnostics"]
        )
        self.assertFalse(worker.exists())
        self.assertEqual((qlogs / "worker.jsonl.1").read_bytes(), worker_bytes)
        self.assertEqual(late.read_bytes(), late_bytes)
        self.assertFalse((qlogs / "late-crossseed.jsonl.1").exists())

    def test_active_writer_concurrency_around_single_rename(self):
        qlogs = self.state / "queue/logs"
        qlogs.mkdir(parents=True, exist_ok=True)
        self.cfg["retention"]["jsonl_max_bytes"] = 30
        self.cfg["retention"]["jsonl_max_files"] = 3

        base = qlogs / "worker.jsonl"
        line1 = '{"event":"line1","pad":"' + "a" * 30 + '"}\n'
        line2 = '{"event":"line2","pad":"' + "b" * 30 + '"}\n'
        base.write_text(line1)

        # Simulate active writer appending via open-write-close right before and after single rename
        real_rename = retention._rename_noreplace_at

        def _writer_before_and_after(dir_fd, src, dst, dst_dir_fd=None):
            with base.open("a", encoding="utf-8") as fh:
                fh.write(line2)
            real_rename(dir_fd, src, dst, dst_dir_fd)
            # Subsequent write creates fresh active file
            with base.open("a", encoding="utf-8") as fh:
                fh.write('{"event":"line3"}\n')

        with patch.object(retention, "_rename_noreplace_at", side_effect=_writer_before_and_after):
            stats = retention.run_retention(self.cfg, respect_baseline=False)

        self.assertEqual(stats["jsonl_rotated"], 1)
        self.assertEqual((qlogs / "worker.jsonl.1").read_text(), line1 + line2)
        self.assertEqual(base.read_text(), '{"event":"line3"}\n')

    def test_separate_purge_requires_proven_exclusivity_and_canonical_ascii(self):
        import fcntl

        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        future_ts = now_ts + 40 * 86400
        old_mtime = now_ts - 40 * 86400
        self.cfg["retention"]["logs_days"] = 30
        self.cfg["retention"]["jsonl_max_bytes"] = 1024
        self.cfg["retention"]["jsonl_max_files"] = 12

        qlogs = self.state / "queue/logs"
        qlogs.chmod(0o700)
        expired_ascii = qlogs / "worker.jsonl.11"
        expired_unicode = qlogs / "worker.jsonl.1\u0661"
        expired_over_bound = qlogs / "worker.jsonl.13"
        expired_leading_zero = qlogs / "worker.jsonl.01"
        legacy_state = qlogs / ".worker.jsonl.rotate-state.json"
        legacy_stash = qlogs / ".worker.jsonl.rotate-stash.test"
        unknown_file = qlogs / "other.log.1"
        for p in (
            expired_ascii,
            expired_unicode,
            expired_over_bound,
            expired_leading_zero,
            legacy_state,
            legacy_stash,
            unknown_file,
        ):
            p.write_text(f"data-{p.name}\n")
            os.utime(p, (old_mtime, old_mtime))

        # 1. run_retention (V2 automatic loop) suspends queue/logs purge and reports diagnostic
        # (use late-crossseed.jsonl.11 which is not in refused_bases
        # due to legacy_state on worker.jsonl)
        late_expired = qlogs / "late-crossseed.jsonl.11"
        late_expired.write_text("data-late-expired\n")
        os.utime(late_expired, (old_mtime, old_mtime))
        stats = retention.run_retention(self.cfg, now_epoch=future_ts, respect_baseline=False)
        self.assertEqual(stats["logs_pruned"], 0)
        self.assertIn(
            "queue/logs:PURGE_REFUSED_NO_PROVEN_EXCLUSIVITY", stats["rotation_diagnostics"]
        )
        self.assertTrue(expired_ascii.exists())
        self.assertTrue(late_expired.exists())

        lock_path = self.state / "queue/logs.lock"
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        qlog_fd = os.open(qlogs, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # 2. Refused without lock_fd or without all_writers_locked=True
            diags: list[str] = []
            self.assertEqual(
                retention.purge_worker_generations_at(
                    qlog_fd,
                    12,
                    30,
                    now_epoch=future_ts,
                    lock_fd=None,
                    all_writers_locked=True,
                    diagnostics=diags,
                ),
                (0, True),
            )
            self.assertEqual(
                retention.purge_worker_generations_at(
                    qlog_fd,
                    12,
                    30,
                    now_epoch=future_ts,
                    lock_fd=lock_fd,
                    all_writers_locked=False,
                    diagnostics=diags,
                ),
                (0, True),
            )
            self.assertTrue(expired_ascii.exists())

            # 3. Refused if directory permissions are not controlled (not 0o700)
            qlogs.chmod(0o755)
            self.assertEqual(
                retention.purge_worker_generations_at(
                    qlog_fd,
                    12,
                    30,
                    now_epoch=future_ts,
                    lock_fd=lock_fd,
                    all_writers_locked=True,
                    diagnostics=diags,
                ),
                (0, True),
            )
            self.assertIn("queue/logs:PURGE_REFUSED_UNCONTROLLED_DIR", diags)
            self.assertTrue(expired_ascii.exists())
            qlogs.chmod(0o700)

            # 4. Suspended purge never touches flock:
            #    a caller-held exclusive lock keeps a second fd blocked
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            other_fd = os.open(lock_path, os.O_RDWR)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                diags_locked: list[str] = []
                self.assertEqual(
                    retention.purge_worker_generations_at(
                        qlog_fd,
                        12,
                        30,
                        now_epoch=future_ts,
                        lock_fd=lock_fd,
                        all_writers_locked=True,
                        diagnostics=diags_locked,
                    ),
                    (0, True),
                )
                self.assertIn("queue/logs:PURGE_REFUSED_NO_PROVEN_EXCLUSIVITY", diags_locked)
                self.assertTrue(expired_ascii.exists())
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(other_fd)
                fcntl.flock(lock_fd, fcntl.LOCK_UN)

            # 5. Even with 0o700 dir, all_writers_locked=True, and uncontended lock_fd,
            #    V2 suspends purge
            #    because cooperating JS writers do not implement a verifiable shared lock protocol.
            diags_v2: list[str] = []
            pruned, refused = retention.purge_worker_generations_at(
                qlog_fd,
                12,
                30,
                now_epoch=future_ts,
                lock_fd=lock_fd,
                all_writers_locked=True,
                diagnostics=diags_v2,
            )
            self.assertEqual((pruned, refused), (0, True))
            self.assertIn("queue/logs:PURGE_REFUSED_NO_PROVEN_EXCLUSIVITY", diags_v2)
            self.assertTrue(expired_ascii.exists())
            self.assertTrue(late_expired.exists())
            self.assertTrue(expired_unicode.exists())
            self.assertTrue(expired_over_bound.exists())
            self.assertTrue(expired_leading_zero.exists())
            self.assertTrue(legacy_state.exists())
            self.assertTrue(legacy_stash.exists())
            self.assertTrue(unknown_file.exists())
        finally:
            os.close(qlog_fd)
            os.close(lock_fd)

    def test_purge_worker_generations_refuses_foreign_temp_lock_and_preserves_canonical(
        self,
    ):
        import tempfile

        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        future_ts = now_ts + 40 * 86400
        old_mtime = now_ts - 40 * 86400

        with tempfile.TemporaryDirectory() as tmp_dir:
            qlogs = Path(tmp_dir)
            qlogs.chmod(0o700)
            canonical_archive = qlogs / "worker.jsonl.2"
            archive_bytes = b'{"historical":"archive","gen":2}\n'
            canonical_archive.write_bytes(archive_bytes)
            os.utime(canonical_archive, (old_mtime, old_mtime))

            qlog_fd = os.open(qlogs, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                with tempfile.TemporaryFile() as foreign_lock:
                    diags: list[str] = []
                    pruned, refused = retention.purge_worker_generations_at(
                        qlog_fd,
                        5,
                        30,
                        now_epoch=future_ts,
                        lock_fd=foreign_lock.fileno(),
                        all_writers_locked=True,
                        diagnostics=diags,
                        allow_unlink=True,
                    )
                    self.assertEqual((pruned, refused), (0, True))
                    self.assertIn("queue/logs:PURGE_REFUSED_NO_PROVEN_EXCLUSIVITY", diags)
                    self.assertTrue(canonical_archive.exists())
                    self.assertEqual(canonical_archive.read_bytes(), archive_bytes)
            finally:
                os.close(qlog_fd)

    def test_durable_json_at_uses_exclusive_staging_and_preserves_invariants(self):
        qlogs = self.state / "queue/logs"
        qlog_fd = os.open(qlogs, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # Subcase 1: Exclusive staging directory is 0o700, temp file stays inside it,
            # no-replace publish moves from stage_fd -> dir_fd, and staging dir is cleaned up.
            observed: list[tuple[int, str, str, int | None, int]] = []
            real_rename_noreplace = retention._rename_noreplace_at

            def _record_publish(
                src_dir_fd: int, src: str, dst: str, dst_dir_fd: int | None = None
            ) -> None:
                stages = [p for p in qlogs.iterdir() if p.name.startswith(".target.json.stage.")]
                self.assertEqual(len(stages), 1)
                stage_mode = retention.stat.S_IMODE(stages[0].stat().st_mode)
                observed.append((src_dir_fd, src, dst, dst_dir_fd, stage_mode))
                # No .tmp file is exposed directly in qlogs
                self.assertEqual([p for p in qlogs.iterdir() if ".target.json.tmp." in p.name], [])
                return real_rename_noreplace(src_dir_fd, src, dst, dst_dir_fd)

            with patch.object(retention, "_rename_noreplace_at", side_effect=_record_publish):
                st = retention.durable_json_at(qlog_fd, "target.json", {"ok": 1}, exclusive=True)

            self.assertEqual(len(observed), 1)
            src_dir_fd, src, dst, dst_dir_fd, stage_mode = observed[0]
            self.assertNotEqual(src_dir_fd, qlog_fd)
            self.assertEqual(dst_dir_fd, qlog_fd)
            self.assertEqual(src, "payload.tmp")
            self.assertEqual(dst, "target.json")
            self.assertEqual(stage_mode, 0o700)
            self.assertEqual((qlogs / "target.json").stat().st_ino, st.st_ino)
            self.assertEqual([p for p in qlogs.iterdir() if ".target.json.stage." in p.name], [])
            (qlogs / "target.json").unlink()

            # Subcase 2: EEXIST during exclusive publish preserves existing target
            # and cleans up stage
            def _eexist_on_publish(
                src_dir_fd: int, src: str, dst: str, dst_dir_fd: int | None = None
            ) -> None:
                (qlogs / dst).write_text('{"existing":"owner"}\n')
                return real_rename_noreplace(src_dir_fd, src, dst, dst_dir_fd)

            with patch.object(retention, "_rename_noreplace_at", side_effect=_eexist_on_publish):
                with self.assertRaises(FileExistsError):
                    retention.durable_json_at(qlog_fd, "target.json", {"ok": 2}, exclusive=True)

            self.assertEqual((qlogs / "target.json").read_text(), '{"existing":"owner"}\n')
            self.assertEqual([p for p in qlogs.iterdir() if ".target.json.stage." in p.name], [])
            (qlogs / "target.json").unlink()

            # Subcase 3: If staging dir name in dir_fd is replaced by a foreign dir before rmdir,
            # cleanup does not remove the foreign directory.
            def _swap_stage_entry_on_publish(
                src_dir_fd: int, src: str, dst: str, dst_dir_fd: int | None = None
            ) -> None:
                stages = [p for p in qlogs.iterdir() if p.name.startswith(".target.json.stage.")]
                self.assertEqual(len(stages), 1)
                stage_path = stages[0]
                real_rename_noreplace(src_dir_fd, src, dst, dst_dir_fd)
                stage_path.rmdir()
                stage_path.mkdir(mode=0o700)
                (stage_path / "keep.txt").write_text("foreign-keep\n")

            with patch.object(
                retention, "_rename_noreplace_at", side_effect=_swap_stage_entry_on_publish
            ):
                retention.durable_json_at(qlog_fd, "target.json", {"ok": 3}, exclusive=True)

            stages_after = [p for p in qlogs.iterdir() if p.name.startswith(".target.json.stage.")]
            self.assertEqual(len(stages_after), 1)
            self.assertEqual((stages_after[0] / "keep.txt").read_text(), "foreign-keep\n")
            (stages_after[0] / "keep.txt").unlink()
            stages_after[0].rmdir()

            # Subcase 4: Non-exclusive update (exclusive=False)
            # and AtomicRenameUnsupportedError cleanup
            retention.durable_json_at(qlog_fd, "target.json", {"ok": 4}, exclusive=False)
            self.assertEqual(json.loads((qlogs / "target.json").read_text()), {"ok": 4})
            self.assertEqual([p for p in qlogs.iterdir() if ".target.json.stage." in p.name], [])
            (qlogs / "target.json").unlink()

            with patch.object(
                retention,
                "_rename_noreplace_at",
                side_effect=retention.AtomicRenameUnsupportedError(95, "unsupported"),
            ):
                with self.assertRaises(retention.AtomicRenameUnsupportedError):
                    retention.durable_json_at(qlog_fd, "target.json", {"ok": 5}, exclusive=True)
            self.assertFalse((qlogs / "target.json").exists())
            self.assertEqual([p for p in qlogs.iterdir() if ".target.json.stage." in p.name], [])
        finally:
            os.close(qlog_fd)

    def test_fair_turns_prevent_starvation_of_reports_and_sent_with_oversized_qlogs(self):
        """Oversized active log in queue/logs > max_scan must not starve cleaner/reports or sent."""
        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        qlogs = self.state / "queue/logs"
        qlogs.mkdir(parents=True, exist_ok=True)
        reports = self.state / "cleaner/reports"
        reports.mkdir(parents=True, exist_ok=True)
        sent = self.state / "notifications/sent"
        sent.mkdir(parents=True, exist_ok=True)

        self.cfg["retention"]["jsonl_max_bytes"] = 1
        self.cfg["retention"]["jsonl_max_files"] = 3

        worker = qlogs / "worker.jsonl"
        worker.write_bytes(b"12345678")  # 8 bytes > threshold 1
        legacy_gen = qlogs / "worker.jsonl.1"
        legacy_gen.write_bytes(b"historical-gen-1\n")
        os.utime(legacy_gen, (now_ts - 90 * 86400, now_ts - 90 * 86400))
        for idx in range(10):
            (qlogs / f"witness-{idx:02d}.txt").write_bytes(b"w\n")

        # Expired reports + non-expired/unknown reports
        exp_report = reports / "cleaner-2020-01-01.json"
        exp_report.write_text("{}\n")
        fresh_report = reports / f"cleaner-{now_dt.date().isoformat()}.json"
        fresh_report.write_text("{}\n")
        for idx in range(5):
            (reports / f"keep-{idx:02d}.txt").write_text("keep\n")

        # Expired sent + pre-existing receipts dedup + fresh sent
        notif_dir = self.state / "notifications"
        (notif_dir / "receipts.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "cleaner_purged_before": None,
                    "cleaner_dates": ["2019-12-31"],
                    "critical_names": [],
                }
            )
        )
        exp_sent = sent / "cleaner-2020-01-02.json"
        exp_sent.write_text("{}\n")
        fresh_sent = sent / f"cleaner-{now_dt.date().isoformat()}.json"
        fresh_sent.write_text("{}\n")
        for idx in range(5):
            (sent / f"keep-{idx:02d}.txt").write_text("keep\n")

        # 1. Budget 0: no entries scanned, rotation refused, nothing pruned
        s0 = retention.run_retention(self.cfg, now_epoch=now_ts, max_scan=0, respect_baseline=False)
        self.assertEqual(s0["entries_scanned"], 0)
        self.assertEqual(s0["reports_pruned"], 0)
        self.assertEqual(s0["sent_pruned"], 0)
        self.assertEqual(s0["jsonl_rotated"], 0)
        self.assertIn("worker.jsonl:ROTATE_STASH_SCAN_INCOMPLETE", s0["rotation_diagnostics"])
        self.assertTrue(exp_report.exists())
        self.assertTrue(exp_sent.exists())

        # 2. Budget 8: multi-cycle progress without starvation, never exceeding max_scan=8
        total_reports = 0
        total_sent = 0
        for cycle in range(6):
            st = retention.run_retention(
                self.cfg, now_epoch=now_ts, max_scan=8, respect_baseline=False
            )
            self.assertLessEqual(st["entries_scanned"], 8, f"cycle {cycle} exceeded max_scan=8")
            self.assertEqual(st["jsonl_rotated"], 0)
            self.assertIn("worker.jsonl:ROTATE_STASH_SCAN_INCOMPLETE", st["rotation_diagnostics"])
            total_reports += st["reports_pruned"]
            total_sent += st["sent_pruned"]
            if total_reports >= 1 and total_sent >= 1:
                break

        self.assertEqual(total_reports, 1)
        self.assertEqual(total_sent, 1)
        self.assertFalse(exp_report.exists())
        self.assertFalse(exp_sent.exists())
        self.assertTrue(fresh_report.exists())
        self.assertTrue(fresh_sent.exists())
        self.assertTrue(legacy_gen.exists())
        self.assertEqual(worker.read_bytes(), b"12345678")
        receipts = json.loads((notif_dir / "receipts.json").read_text())
        self.assertEqual(sorted(receipts["cleaner_dates"]), ["2019-12-31", "2020-01-02"])

    def test_fair_turns_budget_1_and_restart_cursor_accounting(self):
        """Budget 1 makes fair multi-cycle progress across categories;
        restarts account all scans.
        """
        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        qlogs = self.state / "queue/logs"
        qlogs.mkdir(parents=True, exist_ok=True)
        reports = self.state / "cleaner/reports"
        reports.mkdir(parents=True, exist_ok=True)
        sent = self.state / "notifications/sent"
        sent.mkdir(parents=True, exist_ok=True)

        self.cfg["retention"]["jsonl_max_bytes"] = 1
        self.cfg["retention"]["jsonl_max_files"] = 3
        (qlogs / "worker.jsonl").write_bytes(b"12345678")
        for idx in range(5):
            (qlogs / f"witness-{idx:02d}.txt").write_bytes(b"w\n")

        exp_report = reports / "cleaner-2020-01-01.json"
        exp_report.write_text("{}\n")
        exp_sent = sent / "cleaner-2020-01-02.json"
        exp_sent.write_text("{}\n")

        # Budget 1: each cycle scans <= 1 entry and rotates turns fairly across categories
        total_reports = 0
        total_sent = 0
        for _ in range(10):
            st = retention.run_retention(
                self.cfg, now_epoch=now_ts, max_scan=1, respect_baseline=False
            )
            self.assertLessEqual(st["entries_scanned"], 1)
            self.assertEqual(st["jsonl_rotated"], 0)
            total_reports += st["reports_pruned"]
            total_sent += st["sent_pruned"]
            if total_reports == 1 and total_sent == 1:
                break

        self.assertEqual(total_reports, 1)
        self.assertEqual(total_sent, 1)

        # Restart scenario with max_scan=8: multiple unknown entries before expired ones
        for idx in range(5):
            (reports / f"pad-{idx:02d}.txt").write_text("keep\n")
            (sent / f"pad-{idx:02d}.txt").write_text("keep\n")
        exp_report2 = reports / "cleaner-2020-01-03.json"
        exp_report2.write_text("{}\n")
        exp_sent2 = sent / "cleaner-2020-01-04.json"
        exp_sent2.write_text("{}\n")

        pruned_r = 0
        pruned_s = 0
        for cycle in range(12):
            # Simulate process restart: clear in-memory scandir iterators
            for it, _ in list(retention._SCAN_ITERS.values()):
                it.close()
            retention._SCAN_ITERS.clear()
            st = retention.run_retention(
                self.cfg, now_epoch=now_ts, max_scan=8, respect_baseline=False
            )
            self.assertLessEqual(st["entries_scanned"], 8, f"restart cycle {cycle} exceeded 8")
            self.assertIn("worker.jsonl:ROTATE_STASH_SCAN_INCOMPLETE", st["rotation_diagnostics"])
            pruned_r += st["reports_pruned"]
            pruned_s += st["sent_pruned"]
            if pruned_r == 1 and pruned_s == 1:
                break

        self.assertEqual(pruned_r, 1)
        self.assertEqual(pruned_s, 1)
        self.assertFalse(exp_report2.exists())
        self.assertFalse(exp_sent2.exists())

    def test_fair_turns_advance_under_max_ops_with_renewed_radarr_load(self):
        """max_ops saturation must advance and persist scan_turn so reports/sent are not starved."""
        now_dt = datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Europe/Paris"))
        now_ts = now_dt.timestamp()
        radarr_logs = self.state / "pim/radarr/logs"
        radarr_logs.mkdir(parents=True, exist_ok=True)
        reports = self.state / "cleaner/reports"
        reports.mkdir(parents=True, exist_ok=True)
        notif_dir = self.state / "notifications"
        sent = notif_dir / "sent"
        sent.mkdir(parents=True, exist_ok=True)

        (notif_dir / "receipts.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "cleaner_purged_before": None,
                    "cleaner_dates": ["2019-12-31"],
                    "critical_names": [],
                }
            )
        )

        exp_report = reports / "cleaner-2020-01-03.json"
        exp_report.write_text("{}\n")
        fresh_report = reports / f"cleaner-{now_dt.date().isoformat()}.json"
        fresh_report.write_text("{}\n")

        exp_sent = sent / "cleaner-2020-01-04.json"
        exp_sent.write_text("{}\n")
        fresh_sent = sent / f"cleaner-{now_dt.date().isoformat()}.json"
        fresh_sent.write_text("{}\n")

        max_ops = 1
        max_scan = 50
        total_logs = 0
        total_reports = 0
        total_sent = 0
        seen_turns: list[int] = []

        for cycle in range(6):
            # Renew expired Radarr logs before every cycle so Radarr can always saturate max_ops.
            (radarr_logs / f"active-2020-01-{10 + cycle:02d}.jsonl").write_text("old\n")
            (radarr_logs / f"active-2020-02-{10 + cycle:02d}.jsonl").write_text("old\n")

            st = retention.run_retention(
                self.cfg,
                now_epoch=now_ts,
                max_ops=max_ops,
                max_scan=max_scan,
                respect_baseline=False,
            )
            cycle_ops = (
                st["logs_pruned"] + st["reports_pruned"] + st["sent_pruned"] + st["jsonl_rotated"]
            )
            self.assertLessEqual(cycle_ops, max_ops, f"cycle {cycle} exceeded max_ops={max_ops}")
            self.assertLessEqual(
                st["entries_scanned"], max_scan, f"cycle {cycle} exceeded max_scan={max_scan}"
            )
            total_logs += st["logs_pruned"]
            total_reports += st["reports_pruned"]
            total_sent += st["sent_pruned"]

            baseline = json.loads((self.state / retention.BASELINE_FILE).read_text())
            seen_turns.append(baseline["scan_turn"])
            if total_reports >= 1 and total_sent >= 1:
                break

        self.assertGreater(seen_turns[0], 0)
        self.assertGreater(len(set(seen_turns)), 1)
        self.assertGreaterEqual(total_logs, 1)
        self.assertEqual(total_reports, 1)
        self.assertEqual(total_sent, 1)
        self.assertFalse(exp_report.exists())
        self.assertFalse(exp_sent.exists())
        self.assertTrue(fresh_report.exists())
        self.assertTrue(fresh_sent.exists())
        receipts = json.loads((notif_dir / "receipts.json").read_text())
        self.assertEqual(sorted(receipts["cleaner_dates"]), ["2019-12-31", "2020-01-04"])


if __name__ == "__main__":
    unittest.main()
