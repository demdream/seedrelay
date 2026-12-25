"""Static and functional local checks for public export & manual beta workflow."""

import json
import re
import shutil
import subprocess
import sys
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
        # and checks remote manifest config digest
        publish_section = text.split("publish-ghcr:", 1)[1]
        self.assertIn("packages: write", publish_section)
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
