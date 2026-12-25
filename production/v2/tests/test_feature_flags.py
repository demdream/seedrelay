"""PIM, Cleaner retention thresholds and native Unraid notification policy."""

import json
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "production/v2"))
# Imports below require the test-only module search path above.
from backend import engine  # noqa: E402
from configuration import Block, load  # noqa: E402
from notifications import _details, enqueue, observe, summary  # noqa: E402
from service import cleaner_due  # noqa: E402


class FeatureFlags(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cfg = json.loads((ROOT / "production/v2/config.example.json").read_text())
        self.cfg["state"] = str(self.root / "state")
        self.filename = self.root / "config.json"
        self.save()

    def save(self):
        self.filename.write_text(json.dumps(self.cfg))

    def config(self, **env):
        return load(self.filename, environ=env)

    def test_default_is_no_pim_no_cleaner_no_notifications(self):
        c = self.config()
        self.assertFalse(c["pim_enabled"])
        self.assertFalse(c["cleaner"]["enabled"])
        self.assertTrue(c["cleaner"]["dry_run"])
        self.assertFalse(c["notifications"]["enabled"])
        self.assertEqual(c["notifications"]["provider"], "unraid")

    def test_pim_enabled_is_independent_from_cleaner_and_notifier(self):
        a = self.config(SEEDRELAY_PIM_ENABLED="true")
        self.assertTrue(a["pim_enabled"])
        self.assertFalse(a["cleaner"]["enabled"])
        self.assertFalse(a["notifications"]["enabled"])
        b = self.config(
            SEEDRELAY_PIM_ENABLED="false",
            SEEDRELAY_CLEANER_ENABLED="true",
            SEEDRELAY_NOTIFICATIONS_ENABLED="true",
        )
        self.assertFalse(b["pim_enabled"])
        self.assertTrue(b["cleaner"]["enabled"])
        self.assertTrue(b["notifications"]["enabled"])

    def test_min_ratio_and_days_are_numeric_overrides(self):
        c = self.config(
            SEEDRELAY_CLEANER_MIN_RATIO="1.25",
            SEEDRELAY_CLEANER_MIN_SEED_DAYS="45.5",
            SEEDRELAY_CLEANER_RATIO_OPERATOR=">",
            SEEDRELAY_CLEANER_DAYS_OPERATOR=">=",
        )
        self.assertEqual(c["cleaner"]["min_ratio"], 1.25)
        self.assertEqual(c["cleaner"]["min_seed_days"], 45.5)
        self.assertEqual(c["cleaner"]["ratio_operator"], ">")
        self.assertEqual(c["cleaner"]["seed_days_operator"], ">=")
        self.assertEqual(json.loads(self.filename.read_text())["cleaner"]["min_ratio"], 1)
        self.assertEqual(self.config(SEEDRELAY_CLEANER_MIN_RATIO="0")["cleaner"]["min_ratio"], 0)

    def test_numeric_inputs_are_finite_and_strict(self):
        bads = (
            "-1",
            "NaN",
            "Infinity",
            "1e309",
            "1e1",
            "1,25",
            " 1",
            "1 ",
            "true",
            ".",
            "",
            "1.2.3",
            "1s",
        )
        for bad in bads:
            if not bad:
                continue  # blank explicitly means use config.json
            with self.subTest(bad=bad), self.assertRaisesRegex(Block, "OVERRIDE_NUMBER"):
                self.config(SEEDRELAY_CLEANER_MIN_RATIO=bad)
        for bad in ("-1", "NaN", "1,5", "1e3"):
            with self.subTest(days=bad), self.assertRaisesRegex(Block, "OVERRIDE_NUMBER"):
                self.config(SEEDRELAY_CLEANER_MIN_SEED_DAYS=bad)

    def test_zero_zero_allowed_only_in_non_destructive_state(self):
        zeros = {"SEEDRELAY_CLEANER_MIN_RATIO": "0", "SEEDRELAY_CLEANER_MIN_SEED_DAYS": "0"}
        self.config(**zeros)  # Cleaner disabled by default
        self.config(**zeros, SEEDRELAY_CLEANER_ENABLED="true")
        with self.assertRaisesRegex(Block, "ZERO_RETENTION_LIVE_FORBIDDEN:CURRENT"):
            self.config(
                **zeros, SEEDRELAY_CLEANER_ENABLED="true", SEEDRELAY_CLEANER_DRY_RUN="false"
            )
        self.config(**zeros, SEEDRELAY_CLEANER_ENABLED="true", SEEDRELAY_CLEANER_DRY_RUN="true")

    def test_nonzero_threshold_accepted_for_live_qbit_apply(self):
        for ratio, days in (("0", "14"), ("1", "0")):
            with self.subTest(ratio=ratio, days=days):
                # Audit/dry-run mode and live qBit deregistration mode accept nonzero thresholds.
                audit_cfg = self.config(
                    SEEDRELAY_CLEANER_MIN_RATIO=ratio,
                    SEEDRELAY_CLEANER_MIN_SEED_DAYS=days,
                    SEEDRELAY_CLEANER_ENABLED="true",
                    SEEDRELAY_CLEANER_DRY_RUN="true",
                )
                self.assertTrue(audit_cfg["cleaner"]["enabled"])
                self.assertTrue(audit_cfg["cleaner"]["dry_run"])
                live_cfg = self.config(
                    SEEDRELAY_CLEANER_MIN_RATIO=ratio,
                    SEEDRELAY_CLEANER_MIN_SEED_DAYS=days,
                    SEEDRELAY_CLEANER_ENABLED="true",
                    SEEDRELAY_CLEANER_DRY_RUN="false",
                )
                self.assertTrue(live_cfg["cleaner"]["enabled"])
                self.assertFalse(live_cfg["cleaner"]["dry_run"])

    def test_zero_zero_in_current_or_superseded_override_rejected_live(self):
        self.cfg["cleaner"].update(enabled=True, dry_run=False)
        for kind in ("current", "superseded"):
            self.cfg["cleaner"][kind] = {"min_ratio": 0, "min_seed_days": 0}
            self.save()
            with (
                self.subTest(kind=kind),
                self.assertRaisesRegex(Block, "ZERO_RETENTION_LIVE_FORBIDDEN:" + kind.upper()),
            ):
                self.config()
            self.cfg["cleaner"][kind] = {}

    def test_zero_exact_semantics_derive_from_comparison_operator(self):
        c = self.config(SEEDRELAY_CLEANER_MIN_RATIO="0", SEEDRELAY_CLEANER_MIN_SEED_DAYS="0")[
            "cleaner"
        ]
        t = {"ratio": 0.0, "seeding_time": 0}
        self.assertFalse(engine.threshold(t, c, "current"))
        c["seed_days_operator"] = ">="
        self.assertTrue(engine.threshold(t, c, "current"))
        c["ratio_operator"] = ">"
        self.assertFalse(engine.threshold(t, c, "current"))

    def test_cleanup_group_limit_is_configurable_and_zero_invalid(self):
        for value, expected in (("1", 1), ("5", 5), ("unlimited", None), ("", None)):
            with self.subTest(value=value):
                c = self.config(SEEDRELAY_CLEANER_MAX_GROUPS_PER_RUN=value)
                self.assertEqual(c["cleaner"]["max_groups_per_run"], expected)
        for value in ("0", "-1", "1.5", "null", "infinite", "1000000000000"):
            with self.subTest(value=value), self.assertRaisesRegex(Block, "OVERRIDE_GROUP_LIMIT"):
                self.config(SEEDRELAY_CLEANER_MAX_GROUPS_PER_RUN=value)

    def test_invalid_operator_fails_validation(self):
        for name in ("SEEDRELAY_CLEANER_RATIO_OPERATOR", "SEEDRELAY_CLEANER_DAYS_OPERATOR"):
            with self.subTest(name=name), self.assertRaisesRegex(Block, "POLICY_OPERATOR"):
                self.config(**{name: "!="})

    def test_connection_urls_and_username_configurable_without_tokens(self):
        c = self.config(
            SEEDRELAY_QBIT_URL="http://qbit:8080",
            SEEDRELAY_QBIT_USERNAME="custom-user",
            SEEDRELAY_RADARR_URL="http://arr:7878",
            SEEDRELAY_SONARR_URL="https://sonarr:8989",
        )
        self.assertEqual(c["qbit"]["base"], "http://qbit:8080")
        self.assertEqual(c["qbit"]["username"], "custom-user")
        self.assertEqual(c["arr"]["radarr"]["base"], "http://arr:7878")
        self.assertEqual(c["arr"]["sonarr"]["base"], "https://sonarr:8989")
        self.assertEqual(c["qbit"]["secretFile"], "/config/secrets/qbit-password")
        self.assertEqual(c["arr"]["radarr"]["secretFile"], "/config/secrets/radarr-key")
        for bad in ("file:///etc/passwd", "http://user:pass@host", "http://host/path"):
            with self.subTest(url=bad), self.assertRaisesRegex(Block, "API_BASE"):
                self.config(SEEDRELAY_QBIT_URL=bad)

    def test_disabled_cleaner_never_due_but_notifier_can_still_alert(self):
        c = self.config(SEEDRELAY_NOTIFICATIONS_ENABLED="true")
        now = datetime(2026, 11, 13, 5, 0, tzinfo=ZoneInfo("Europe/Paris"))
        self.assertFalse(cleaner_due(c, now, "2026-11-12"))
        self.assertTrue(enqueue(c, "critical", code="PIM_FATAL"))
        self.assertEqual(
            len(list((Path(c["state"]) / "notifications/pending").glob("critical-*.json"))), 1
        )
        c["cleaner"]["enabled"] = True
        self.assertTrue(cleaner_due(c, now, "2026-11-12"))
        self.assertFalse(cleaner_due(c, now, "2026-11-13"))

    def test_notification_is_unraid_only_no_bots_in_config(self):
        c = self.config(SEEDRELAY_NOTIFICATIONS_ENABLED="true")
        self.assertEqual(c["notifications"], {"enabled": True, "provider": "unraid"})
        self.cfg["notifications"]["provider"] = "telegram"
        self.save()
        with self.assertRaisesRegex(Block, "NOTIFICATIONS_CONFIG"):
            self.config()

    def test_dry_run_report_cannot_be_read_as_real_deletion(self):
        data = summary()
        data["dry_run"] = True
        observe(data, {"mode": "audit", "selected": 3, "groups": [], "errors": []})
        report = _details(data, "simulation")
        self.assertIn("SIMULATION", report)
        self.assertIn("3", report)
        self.assertIn("Torrents supprimés : 0", report)

    def test_all_exposed_unraid_and_compose_vars_exist(self):
        xml = ET.parse(ROOT / "production/v2/seedrelay.xml").getroot()
        targets = {x.get("Target") for x in xml.findall("Config") if x.get("Type") == "Variable"}
        compose = (ROOT / "production/v2/compose.yml").read_text()
        env = (ROOT / "production/v2/.env.example").read_text()
        for name in (
            "SEEDRELAY_PIM_ENABLED",
            "SEEDRELAY_CLEANER_ENABLED",
            "SEEDRELAY_CLEANER_DRY_RUN",
            "SEEDRELAY_CLEANER_MIN_RATIO",
            "SEEDRELAY_CLEANER_MIN_SEED_DAYS",
            "SEEDRELAY_CLEANER_RATIO_OPERATOR",
            "SEEDRELAY_CLEANER_DAYS_OPERATOR",
            "SEEDRELAY_CLEANER_MAX_GROUPS_PER_RUN",
            "SEEDRELAY_NOTIFICATIONS_ENABLED",
            "SEEDRELAY_QBIT_URL",
            "SEEDRELAY_QBIT_USERNAME",
            "SEEDRELAY_RADARR_URL",
            "SEEDRELAY_SONARR_URL",
        ):
            with self.subTest(name=name):
                self.assertIn(name, targets)
                self.assertIn(name, compose)
                self.assertIn(name, env)


if __name__ == "__main__":
    unittest.main()
