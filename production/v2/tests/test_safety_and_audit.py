"""Targeted V2 tests for fail-closed destructive cleaning and audit fixes."""

import http.client
import importlib.util
import json
import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "production/v2"))
import service  # noqa: E402
from backend import engine  # noqa: E402
from cleaning import ExternalExclusionContract, Revalidator, run, run_disk_cleanup  # noqa: E402
from configuration import Block, load, secret  # noqa: E402
from test_v2 import HASH, Fixture  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "unraid_share_audit_targeted", ROOT / "production/v2/host/unraid-share-audit.py"
)
share_audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(share_audit)


def make_user_owned_tempdir():
    base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    temp = tempfile.TemporaryDirectory(dir=base)
    os.chown(temp.name, -1, os.getegid())
    return temp


class FailClosedDestructiveCleaning(unittest.TestCase):
    def setUp(self):
        self.temp = make_user_owned_tempdir()
        self.addCleanup(self.temp.cleanup)
        self.f = Fixture(self.temp.name)
        self.addCleanup(self.f.close)

    def test_normal_apply_completes_qbit_and_disk_while_direct_run_disk_cleanup_checks_exclusion(
        self,
    ):
        pin, guard = self.f.pin()
        before_media = engine.sig(self.f.target)
        result = run(self.f.backend(), True)
        self.assertEqual(result["mode"], "completed")
        self.assertEqual(result["qbit_deregistration"], "completed")
        self.assertEqual(result["disk_cleanup"], "completed")
        self.assertEqual(result["removed_torrents"], 1)
        self.assertEqual(result["removed_entries"], 2)
        self.assertEqual(self.f.ts, [])
        self.assertEqual(
            [d for p, d in self.f.posts if p.endswith("/delete")],
            [{"hashes": [HASH], "deleteFiles": ["false"]}],
        )
        export_file = Path(self.f.config["state"]) / "cleaner" / f"{HASH}.torrent"
        self.assertTrue(export_file.is_file())
        self.assertEqual(engine.sig(self.f.target), before_media)
        self.assertFalse(pin.exists())
        self.assertFalse(self.f.source.exists())
        self.assertEqual(engine.read(guard)["status"], "retired")
        tx = engine.read(Path(self.f.config["state"]) / "cleaner/transaction.json")
        self.assertEqual(tx["phase"], "done")

        # Direct run_disk_cleanup without ExternalExclusionContract still enforces contract.
        backend = self.f.backend()
        with self.assertRaisesRegex(engine.Block, "DESTRUCTIVE_CLEANER_NO_RUNTIME_EXCLUSION"):
            run_disk_cleanup(
                backend,
                tx,
                backend.state / "transaction.json",
                Revalidator(backend),
                exclusion=None,
            )

    def test_destructive_run_with_zero_eligible_groups_does_not_mutate(self):
        self.f.pin()
        self.f.ts[0]["ratio"] = 0.1
        report = run(self.f.backend(), True)
        self.assertEqual(report["mode"], "audit")
        self.assertEqual(report["selected"], 0)
        self.assertEqual(self.f.posts, [])

    def test_resume_with_inconsistent_unlink_intent_blocks_without_guessing(self):
        self.f.pin()
        jp = self.f.backend().state / "transaction.json"
        engine.durable(
            jp,
            {
                "id": "tx-1",
                "phase": "torrents_removed",
                "groups": [],
                "removed": [],
                "db": self.f.backend().databases()[0],
                "config": engine.digest(self.f.config),
                "torrent_keys": [],
                "unlink_intent": "/tmp/fake-pin",
                "unlinked": [],
            },
        )
        with self.assertRaisesRegex(
            engine.Block, "QBIT_STRUCTURE_CHANGED|UNRESOLVED_UNLINK_INTENT"
        ):
            run(self.f.backend(), "resume")
        self.assertEqual(self.f.posts, [])

    def test_non_contract_or_false_exclusion_is_rejected(self):
        self.f.pin()

        class DuckTypedFake:
            def assert_exclusive(self, stage):
                return True

        class FailingContract(ExternalExclusionContract):
            def __init__(self, fail_stage):
                self.fail_stage = fail_stage

            def assert_exclusive(self, stage):
                return stage != self.fail_stage

        for fake in (True, {"exclusive": True}, DuckTypedFake()):
            with (
                self.subTest(fake=type(fake).__name__),
                self.assertRaisesRegex(engine.Block, "DESTRUCTIVE_CLEANER_NO_RUNTIME_EXCLUSION"),
            ):
                run(self.f.backend(), True, exclusion=fake)

        with self.assertRaisesRegex(engine.Block, "EXTERNAL_EXCLUSION_UNVERIFIED"):
            run(self.f.backend(), True, exclusion=FailingContract("revalidate"))
        self.assertEqual(self.f.posts, [])
        self.assertTrue(self.f.source.is_symlink())

    def test_audit_and_dry_run_modes_remain_usable_without_exclusion(self):
        self.f.pin()
        audit_report = run(self.f.backend(), False)
        self.assertEqual(audit_report["mode"], "audit")
        self.assertEqual(audit_report["selected"], 1)
        self.assertEqual(self.f.posts, [])

        self.f.config["cleaner"]["dry_run"] = True
        dry_report = run(self.f.backend(), True)
        self.assertEqual(dry_report["mode"], "audit")
        self.assertEqual(dry_report["selected"], 1)
        self.assertEqual(self.f.posts, [])
        self.assertEqual(service.run_scheduled_cleaner(self.f.config), 0)
        self.assertEqual(self.f.posts, [])

    def test_production_config_load_allows_qbit_apply_but_mount_contract_never_unlocks_disk(self):
        # mount_contract is all-true (administrative assertion only), never a runtime fence.
        self.f.config["cleaner"].update(enabled=True, dry_run=False)
        self.f.save()
        loaded = load(self.f.filename, environ={})
        self.assertTrue(loaded["cleaner"]["enabled"])
        self.assertFalse(loaded["cleaner"]["dry_run"])

        self.f.config["cleaner"].update(enabled=False, dry_run=True)
        self.f.save()
        loaded_env = load(
            self.f.filename,
            environ={"SEEDRELAY_CLEANER_ENABLED": "true", "SEEDRELAY_CLEANER_DRY_RUN": "false"},
        )
        self.assertTrue(loaded_env["cleaner"]["enabled"])
        self.assertFalse(loaded_env["cleaner"]["dry_run"])


class AuditHardeningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.f = Fixture(self.temp.name)
        self.addCleanup(self.f.close)

    def test_disarm_preserves_first_root_cause_and_does_not_overwrite(self):
        self.f.config["notifications"]["enabled"] = True
        service.disarm(self.f.config, "PIM_FATAL")
        latch = Path(self.f.config["state"]) / "DISARMED.json"
        first = json.loads(latch.read_text())
        self.assertEqual(first["reason"], "PIM_FATAL")

        service.disarm(self.f.config, "CONFIG_CHANGED_RESTART_REQUIRED")
        after = json.loads(latch.read_text())
        self.assertEqual(after, first)
        pending = list(
            (Path(self.f.config["state"]) / "notifications/pending").glob("critical-*.json")
        )
        self.assertEqual(len(pending), 1)

    def test_error_code_preserves_structured_suffix_and_redacts_secrets(self):
        self.assertEqual(
            service.error_code(Block("ZERO_RETENTION_LIVE_FORBIDDEN:CURRENT")),
            "ZERO_RETENTION_LIVE_FORBIDDEN:CURRENT",
        )
        self.assertEqual(
            service.error_code(RuntimeError("http://admin:supersecret@10.0.0.1:8080/api")),
            "RuntimeError",
        )
        self.assertEqual(
            service.error_code(OSError("/config/secrets/qbit-password")),
            "OSError",
        )

    def test_pim_journals_rejects_rollback_errors_and_bad_running_txid(self):
        state = Path(self.f.config["state"])
        tx = state / "pim/radarr/state/transactions/v34-bad.json"
        tx.write_text(json.dumps({"phase": "rolled-back", "rollbackErrors": ["UNLINK_FAILED"]}))
        with self.assertRaisesRegex(Block, "PIM_ROLLBACK_ERRORS"):
            service.pim_journals(state)
        tx.unlink()

        job = state / "queue/jobs" / ("a" * 64 + ".json")
        job.write_text(json.dumps({"id": "a" * 64, "state": "RUNNING", "txId": "not-hex"}))
        with self.assertRaisesRegex(Block, "PIM_JOB_CORRUPT"):
            service.pim_journals(state)

    def test_relative_parent_symlink_recorded_as_unresolved_not_scan_crash(self):
        self.f.pin()
        bad_link = self.f.download / "escape.mkv"
        bad_link.symlink_to("../Movies/movie.mkv")
        report = run(self.f.backend(), False)
        self.assertEqual(report["selected"], 0)
        self.assertTrue(
            any(
                e["path"] == str(bad_link) and e["reason"] == "UNRESOLVED_LINK"
                for e in report["errors"]
            ),
            report["errors"],
        )

    def test_incomplete_http_read_on_mutation_marks_uncertain(self):
        backend = self.f.backend()
        backend.login()
        with patch.object(
            backend.http,
            "request",
            side_effect=http.client.IncompleteRead(b"partial"),
        ):
            with self.assertRaisesRegex(engine.Block, "MUTATION_RESPONSE_UNCERTAIN"):
                backend.q("torrents/delete", {"hashes": HASH, "deleteFiles": "false"})

    def test_qbit_login_requires_sid_cookie_and_hides_transport_errors(self):
        backend = self.f.backend()
        backend.http.cookies.clear()
        with patch.object(backend.http, "request", return_value=b"Ok."):
            backend.http.last_status = 200
            with self.assertRaisesRegex(engine.Block, "QBIT_AUTH_FAILED"):
                backend.login()
        with patch.object(backend.http, "request", side_effect=OSError("http://secret@badhost")):
            with self.assertRaisesRegex(engine.Block, "QBIT_AUTH_FAILED"):
                backend.login()

    def test_arr_missing_path_raises_structured_block(self):
        self.f.movies[0]["movieFile"] = {"id": 10, "size": 23}
        self.f.movies[0].pop("path", None)
        with self.assertRaisesRegex(engine.Block, "ARR_FILE_PATH_MISSING"):
            self.f.backend().databases()

    def test_secret_path_confinement_and_atomic_read(self):
        self.f.config["cleaner"].update(enabled=False, dry_run=True)
        unsafe_secret = Path(self.f.config["state"]) / "leaked-secret"
        unsafe_secret.write_text("token")
        self.f.config["qbit"]["secretFile"] = str(unsafe_secret)
        self.f.save()
        with self.assertRaisesRegex(Block, "SECRET_PATH_UNSAFE"):
            load(self.f.filename, environ={})

        link = self.f.root / "secret-link"
        link.symlink_to(self.f.root / "secret")
        with self.assertRaisesRegex(Block, "SECRET_FILE"):
            secret(str(link))

        multiline = self.f.root / "secret-multi"
        multiline.write_text("line1\nline2\n")
        with self.assertRaisesRegex(Block, "SECRET_VALUE"):
            secret(str(multiline))

        oversized = self.f.root / "secret-big"
        oversized.write_text("x" * 5000)
        with self.assertRaisesRegex(Block, "SECRET_FILE"):
            secret(str(oversized))

    def test_share_audit_supports_non_default_downloads_share_name(self):
        mnt = self.f.root / "custom-mnt"
        shares = self.f.root / "custom-shares"
        (mnt / "disk1/Movies/Films").mkdir(parents=True)
        (mnt / "disk1/Torrents").mkdir(parents=True)
        (mnt / "nvme/Torrents").mkdir(parents=True)
        shares.mkdir()
        (shares / "Movies.cfg").write_text('shareInclude="disk1"\nshareUseCache="no"\n')
        (shares / "Torrents.cfg").write_text(
            'shareInclude="disk1"\nshareUseCache="yes"\nshareCachePool="nvme"\n'
        )
        topology = {
            "native_roots": ["/storage/disk1", "/storage/nvme"],
            "pins": {
                "stores": [
                    {
                        "mediaRoot": "/media/movies",
                        "root": "/pim-pins/movies",
                        "backends": [
                            {
                                "mediaRoot": "/storage/disk1/Movies/Films",
                                "pinRoot": "/storage/disk1/PimPins/movies",
                            }
                        ],
                    }
                ],
                "downloadBackends": [
                    "/storage/disk1/Torrents",
                    "/storage/nvme/Torrents",
                ],
            },
        }
        result = share_audit.check(
            topology,
            str(mnt),
            str(shares),
            is_mount=lambda p: Path(p).name in ("disk1", "nvme"),
        )
        self.assertTrue(result["ok"], result)
        self.assertIn("Torrents", result["shares"])

    def test_template_dockerfile_and_ca_profile_consistency(self):
        tpl = ET.parse(ROOT / "production/v2/seedrelay.xml").getroot()
        self.assertEqual(tpl.tag, "Container")
        self.assertEqual(tpl.get("version"), "2")
        self.assertEqual(tpl.findtext("Privileged"), "false")
        self.assertEqual(tpl.findtext("Beta"), "true")
        self.assertIn("Status:Beta", tpl.findtext("Category") or "")
        overview = tpl.findtext("Overview") or ""
        self.assertIn("dry_run=true", overview)
        self.assertIn("TOCTOU", overview)
        self.assertNotIn("NO-GO", overview)
        self.assertEqual(tpl.findtext("Repository"), "ghcr.io/demdream/seedrelay:2.0.0-beta.1")

        self.assertEqual(
            tpl.findtext("Support"),
            "https://github.com/demdream/seedrelay/issues",
        )
        self.assertEqual(
            tpl.findtext("TemplateURL"),
            "https://raw.githubusercontent.com/demdream/seedrelay/main/production/v2/seedrelay.xml",
        )
        self.assertEqual(
            tpl.findtext("Icon"),
            "https://raw.githubusercontent.com/demdream/seedrelay/main/docs/ca/seedrelay-icon.svg",
        )

        dockerfile = (ROOT / "Dockerfile").read_text()
        self.assertIn("SEEDRELAY_CONFIG_FILE=/config/config.json", dockerfile)
        self.assertNotIn("SEEDRELAY_CONFIG=/config/config.json", dockerfile)

        draft_profile_path = ROOT / "docs/ca/ca_profile.draft.xml"
        if draft_profile_path.exists():
            profile = ET.parse(draft_profile_path).getroot()
            self.assertEqual(profile.tag, "Maintainer")
            self.assertTrue((profile.findtext("Profile") or "").strip())

        root_profile = ET.parse(ROOT / "ca_profile.xml").getroot()
        self.assertEqual(root_profile.tag, "CommunityApplications")
        self.assertTrue((root_profile.findtext("Profile") or "").strip())
        self.assertEqual(
            root_profile.findtext("WebPage"),
            "https://github.com/demdream/seedrelay",
        )
        for optional_url_tag in ("Icon", "Forum"):
            val = (root_profile.findtext(optional_url_tag) or "").strip()
            self.assertEqual(
                val, "", f"{optional_url_tag} must stay empty until verified public URL exists"
            )

        icon_svg = ET.parse(ROOT / "docs/ca/seedrelay-icon.svg").getroot()
        self.assertTrue(icon_svg.tag.endswith("svg"))


if __name__ == "__main__":
    unittest.main()
