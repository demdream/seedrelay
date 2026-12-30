"""Static and functional local checks for public export & manual beta workflow."""

import hashlib
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/publish-v2-beta.yml"
EXPORT_SCRIPT = ROOT / "production/tools/export_public.py"


class ReleaseStagingTests(unittest.TestCase):
    def test_single_ca_container_template_and_approved_mit_license(self):
        containers = []
        for xml_path in sorted(ROOT.rglob("*.xml")):
            if ".git" in xml_path.parts or "build" in xml_path.parts:
                continue
            root = ET.parse(xml_path).getroot()
            if root.tag == "Container":
                containers.append(str(xml_path.relative_to(ROOT)))
        self.assertEqual(containers, ["production/v2/seedrelay.xml"])
        license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertTrue(
            license_text.startswith("MIT License\n\nCopyright (c) 2026 Demdream Contributors\n")
        )
        self.assertNotIn("DRAFT ONLY", license_text)

    def test_publish_workflow_hardening_and_exact_promotion(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        # Manual trigger only, publish defaults to false
        self.assertIn("workflow_dispatch:", text)
        self.assertRegex(text, r"publish:\s*\n(?:.*\n){0,4}\s*default:\s*false\b")
        # No direct ${{ inputs.* }} interpolation inside shell run: blocks
        in_run = False
        run_indent = 0
        for lineno, line in enumerate(text.splitlines(), 1):
            stripped = line.lstrip()
            indent = len(line) - len(stripped)
            if re.match(r"^(?:-\s+)?run:\s*\|", stripped):
                in_run = True
                run_indent = indent
                continue
            if in_run:
                if stripped and indent <= run_indent and not stripped.startswith("#"):
                    in_run = False
                else:
                    self.assertNotIn(
                        "${{ inputs.",
                        line,
                        f"Direct input interpolation in shell at line {lineno}: {line}",
                    )

        # Bounded to demdream/seedrelay and approved refs
        self.assertIn("demdream/seedrelay", text)
        self.assertIn("refs/heads/main", text)
        self.assertIn("source_run_id", text)
        self.assertIn("ZERO_RETENTION_LIVE_FORBIDDEN:CURRENT", text)

        # Stage builds once with rewrite-timestamp=true and transfers exact archive
        self.assertIn("rewrite-timestamp=true", text)
        self.assertIn('--build-arg SEEDRELAY_COMMIT="${SEEDRELAY_COMMIT}"', text)
        self.assertIn("org.opencontainers.image.revision", text)
        self.assertIn("seedrelay-v2-staged-image", text)
        self.assertIn("sha256sum -c seedrelay-v2-amd64.tar.sha256", text)

        # publish-ghcr has minimal permissions, never rebuilds,
        # verifies independent source-run provenance, and checks remote manifest config digest
        publish_section = text.split("publish-ghcr:", 1)[1]
        self.assertIn("packages: write", publish_section)
        self.assertIn("actions: read", publish_section)
        self.assertIn("contents: read", publish_section)
        self.assertIn("actions/checkout@v4", publish_section)
        self.assertIn("verify_release_promotion.py", publish_section)
        self.assertIn("actions/runs/${SOURCE_RUN_ID}", publish_section)
        self.assertIn("actions/runs/${SOURCE_RUN_ID}/jobs", publish_section)
        self.assertIn("actions/runs/${SOURCE_RUN_ID}/artifacts", publish_section)
        self.assertIn("org.opencontainers.image.revision", publish_section)
        self.assertIn("download-artifact@v4", publish_section)
        self.assertIn("docker load -i", publish_section)
        self.assertIn("docker tag", publish_section)
        self.assertIn("docker push", publish_section)
        self.assertIn("remote_config_digest", publish_section)
        self.assertIn("Tar SHA256:", publish_section)
        self.assertIn("Manifest Digest:", publish_section)
        self.assertNotIn("build-push-action", publish_section)
        self.assertNotIn("docker build", publish_section)
        self.assertNotIn("setup-buildx-action", publish_section)

        # Image tag strict validation logic rejects bad tags and accepts valid version
        pattern = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?$")
        self.assertIsNotNone(pattern.fullmatch("2.0.0-beta.1"))
        self.assertIsNotNone(pattern.fullmatch("2.0.0-preview.23"))
        for bad in ("latest", "2.0.0-beta.1; id", "2.0.0/../../x", "v2.0.0", "2.0.0\nrm"):
            self.assertIsNone(pattern.fullmatch(bad), f"Should reject {bad!r}")

    def test_source_run_promotion_validation_is_deterministic_and_fail_closed(self):
        helper_path = ROOT / "production/v2/ci/verify_release_promotion.py"
        self.assertTrue(helper_path.is_file(), f"Missing helper {helper_path}")
        spec = importlib.util.spec_from_file_location("verify_release_promotion", helper_path)
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)

        commit = "a" * 40
        other_commit = "b" * 40
        image_tag = "2.0.0-beta.1"
        repo = "demdream/seedrelay"
        workflow_path = ".github/workflows/publish-v2-beta.yml"

        def make_run(**overrides):
            data = {
                "id": 123456,
                "path": workflow_path,
                "event": "workflow_dispatch",
                "status": "completed",
                "conclusion": "success",
                "head_branch": "main",
                "head_sha": commit,
                "repository": {"full_name": repo},
                "head_repository": {"full_name": repo},
            }
            data.update(overrides)
            return data

        def make_jobs(conclusion="success", status="completed", name="stage-and-verify"):
            return {
                "jobs": [
                    {
                        "id": 999,
                        "name": name,
                        "status": status,
                        "conclusion": conclusion,
                    }
                ]
            }

        def make_artifacts(run_id=123456, expired=False, name="seedrelay-v2-staged-image"):
            return {
                "artifacts": [
                    {
                        "id": 777,
                        "name": name,
                        "expired": expired,
                        "workflow_run": {"id": run_id},
                    }
                ]
            }

        def make_staged_dir(
            tmp_path: Path,
            *,
            revision: str = commit,
            version: str = image_tag,
            source: str = "https://github.com/demdream/seedrelay",
            user: str = "99:100",
            arch: str = "amd64",
            corrupt_sha: bool = False,
            wrong_image_id: bool = False,
            containerd: bool = False,
            wrong_manifest_config: bool = False,
            corrupt_manifest: bool = False,
            mismatched_layers: bool = False,
        ) -> Path:
            staged = tmp_path / "staged"
            staged.mkdir(parents=True, exist_ok=True)
            cfg_obj = {
                "architecture": arch,
                "os": "linux",
                "config": {
                    "User": user,
                    "Labels": {
                        "org.opencontainers.image.revision": revision,
                        "org.opencontainers.image.version": version,
                        "org.opencontainers.image.source": source,
                    },
                },
            }
            cfg_bytes = json.dumps(cfg_obj).encode("utf-8")
            cfg_digest = hashlib.sha256(cfg_bytes).hexdigest()
            cfg_name = f"blobs/sha256/{cfg_digest}"
            manifest = [{"Config": cfg_name, "RepoTags": [f"seedrelay:{version}"], "Layers": []}]
            tar_path = staged / "seedrelay-v2-amd64.tar"
            members = [
                (cfg_name, cfg_bytes),
                ("manifest.json", json.dumps(manifest).encode("utf-8")),
            ]
            image_id = f"sha256:{cfg_digest}"
            if containerd:
                oci_manifest = {
                    "schemaVersion": 2,
                    "config": {
                        "digest": "sha256:" + ("e" * 64 if wrong_manifest_config else cfg_digest),
                        "size": len(cfg_bytes),
                    },
                    "layers": [{"digest": "sha256:" + "d" * 64}] if mismatched_layers else [],
                }
                raw_manifest = json.dumps(oci_manifest).encode("utf-8")
                manifest_digest = hashlib.sha256(raw_manifest).hexdigest()
                image_id = f"sha256:{manifest_digest}"
                index = {
                    "schemaVersion": 2,
                    "manifests": [
                        {
                            "mediaType": "application/vnd.oci.image.manifest.v1+json",
                            "digest": image_id,
                            "size": len(raw_manifest),
                        }
                    ],
                }
                members.extend(
                    [
                        ("index.json", json.dumps(index).encode("utf-8")),
                        (
                            f"blobs/sha256/{manifest_digest}",
                            raw_manifest + b" " if corrupt_manifest else raw_manifest,
                        ),
                    ]
                )
            with tarfile.open(tar_path, "w") as tar:
                for arcname, payload in members:
                    info = tarfile.TarInfo(arcname)
                    info.size = len(payload)
                    tar.addfile(info, io.BytesIO(payload))
            tar_sha = hashlib.sha256(tar_path.read_bytes()).hexdigest()
            if corrupt_sha:
                tar_sha = "0" * 64
            (staged / "seedrelay-v2-amd64.tar.sha256").write_text(
                f"{tar_sha}  seedrelay-v2-amd64.tar\n", encoding="utf-8"
            )
            if wrong_image_id:
                image_id = f"sha256:{'f' * 64}"
            (staged / "seedrelay-v2-amd64.image-id").write_text(image_id + "\n", encoding="utf-8")
            return staged

        # Valid main promotion
        res = helper.verify_source_run(
            run_payload=make_run(),
            jobs_payload=make_jobs(),
            artifacts_payload=make_artifacts(),
            source_run_id="123456",
            current_run_id="654321",
            expected_repo=repo,
            expected_ref="refs/heads/main",
            expected_sha=commit,
        )
        self.assertEqual(res["source_run_id"], 123456)
        self.assertEqual(res["head_sha"], commit)

        # Valid tag promotion
        res_tag = helper.verify_source_run(
            run_payload=make_run(head_branch="v2.0.0-beta.1"),
            jobs_payload=make_jobs(),
            artifacts_payload=make_artifacts(),
            source_run_id="123456",
            current_run_id="654321",
            expected_repo=repo,
            expected_ref="refs/tags/v2.0.0-beta.1",
            expected_sha=commit,
        )
        self.assertEqual(res_tag["head_branch"], "v2.0.0-beta.1")

        # Invalid source_run_id / workflow / conclusion / SHA / ref / artifact cases
        bad_run_cases = [
            ("non_numeric_run_id", dict(source_run_id="123abc")),
            ("self_run_id", dict(source_run_id="654321")),
            ("run_id_mismatch", dict(run_payload=make_run(id=999999))),
            ("wrong_workflow", dict(run_payload=make_run(path=".github/workflows/ci.yml"))),
            ("wrong_event", dict(run_payload=make_run(event="pull_request"))),
            ("wrong_repo", dict(run_payload=make_run(repository={"full_name": "evil/seedrelay"}))),
            ("conclusion_failure", dict(run_payload=make_run(conclusion="failure"))),
            ("status_in_progress", dict(run_payload=make_run(status="in_progress"))),
            ("stage_job_skipped", dict(jobs_payload=make_jobs(conclusion="skipped"))),
            ("stage_job_missing", dict(jobs_payload=make_jobs(name="other-job"))),
            ("unapproved_ref", dict(expected_ref="refs/heads/feature/test")),
            ("cross_ref_mismatch", dict(run_payload=make_run(head_branch="v2.0.0-beta.1"))),
            ("invalid_sha", dict(expected_sha="not-a-sha")),
            ("sha_mismatch", dict(run_payload=make_run(head_sha=other_commit))),
            ("artifact_missing", dict(artifacts_payload=make_artifacts(name="other"))),
            ("artifact_expired", dict(artifacts_payload=make_artifacts(expired=True))),
            ("artifact_wrong_run", dict(artifacts_payload=make_artifacts(run_id=888888))),
        ]
        for label, overrides in bad_run_cases:
            with self.subTest(case=label):
                kwargs = dict(
                    run_payload=make_run(),
                    jobs_payload=make_jobs(),
                    artifacts_payload=make_artifacts(),
                    source_run_id="123456",
                    current_run_id="654321",
                    expected_repo=repo,
                    expected_ref="refs/heads/main",
                    expected_sha=commit,
                )
                kwargs.update(overrides)
                with self.assertRaises(helper.PromotionValidationError):
                    helper.verify_source_run(**kwargs)

        # Valid staged OCI tar + metadata verification, and failure cases
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            valid_dir = make_staged_dir(tmp_path / "ok")
            meta = helper.verify_staged_image(
                staged_dir=valid_dir,
                expected_sha=commit,
                expected_version=image_tag,
            )
            self.assertEqual(meta["revision"], commit)
            self.assertEqual(meta["version"], image_tag)

            containerd_dir = make_staged_dir(tmp_path / "oci", containerd=True)
            containerd_meta = helper.verify_staged_image(
                staged_dir=containerd_dir,
                expected_sha=commit,
                expected_version=image_tag,
            )
            self.assertEqual(
                containerd_meta["image_id"],
                (containerd_dir / "seedrelay-v2-amd64.image-id").read_text().strip(),
            )
            self.assertNotEqual(containerd_meta["image_id"], containerd_meta["config_digest"])

            bad_image_cases = [
                ("oci_wrong_config", dict(containerd=True, wrong_manifest_config=True)),
                ("oci_corrupt_manifest", dict(containerd=True, corrupt_manifest=True)),
                ("oci_mismatched_layers", dict(containerd=True, mismatched_layers=True)),
                ("oci_wrong_id", dict(containerd=True, wrong_image_id=True)),
                ("revision_mismatch", dict(revision=other_commit)),
                ("revision_missing", dict(revision="")),
                ("version_mismatch", dict(version="2.0.0-beta.9")),
                ("source_mismatch", dict(source="https://github.com/evil/seedrelay")),
                ("root_user", dict(user="0:0")),
                ("wrong_arch", dict(arch="arm64")),
                ("corrupt_tar_sha256", dict(corrupt_sha=True)),
                ("wrong_image_id", dict(wrong_image_id=True)),
            ]
            for label, opts in bad_image_cases:
                with self.subTest(image_case=label):
                    bad_dir = make_staged_dir(tmp_path / label, **opts)
                    with self.assertRaises(helper.PromotionValidationError):
                        helper.verify_staged_image(
                            staged_dir=bad_dir,
                            expected_sha=commit,
                            expected_version=image_tag,
                        )

    @unittest.skipUnless(
        EXPORT_SCRIPT.is_file() and (ROOT / ".git").exists() and shutil.which("git"),
        "requires git executable, source git repository and export_public.py",
    )
    def test_export_public_is_deterministic_and_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            out1 = Path(tmp) / "exp1"
            out2 = Path(tmp) / "exp2"
            r1 = subprocess.run(
                [sys.executable, str(EXPORT_SCRIPT), "--sha", "HEAD", "--output", str(out1)],
                capture_output=True,
                text=True,
                check=True,
            )
            r2 = subprocess.run(
                [sys.executable, str(EXPORT_SCRIPT), "--sha", "HEAD", "--output", str(out2)],
                capture_output=True,
                text=True,
                check=True,
            )
            d1 = json.loads(r1.stdout)
            d2 = json.loads(r2.stdout)
            self.assertEqual(d1["export"]["tree_sha256"], d2["export"]["tree_sha256"])
            self.assertEqual(d1["export"]["file_count"], d2["export"]["file_count"])
            self.assertFalse((out1 / ".git").exists())
            self.assertEqual((out1 / "LICENSE").read_bytes(), (ROOT / "LICENSE").read_bytes())
            self.assertFalse((out1 / "docs/ca/LICENSE.MIT.draft").exists())
            self.assertFalse((out1 / "production/v2/examples/tower-share-topology.json").exists())
            self.assertTrue((out1 / "docker/Dockerfile.production-test").is_file())
            self.assertTrue((out1 / "production/v2/seedrelay.xml").is_file())


if __name__ == "__main__":
    unittest.main()
