"""The administrator tool and policy documentation must ship with V2."""

import importlib.util
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "production/v2/package.py"


class PostImportDelivery(unittest.TestCase):
    def test_preview10_bundle_contains_reviewed_cleaner_and_late_reconciler(self):
        spec = importlib.util.spec_from_file_location("postimport_package", PACKAGE)
        package = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(package)
        self.assertEqual(package.VERSION, "2.0.0-beta.1")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "out"
            output.mkdir()
            archive = package.build(output)
            with tarfile.open(archive) as tar:
                members = {n.split("/", 1)[1]: n for n in tar.getnames() if "/" in n}
                for name in (
                    "PIM-POSTIMPORT.md",
                    "MODULE-SETTINGS.md",
                    "LATE-CROSSSEED.md",
                    "production/v2/late-crossseed.js",
                    "production/pim/release/shared/late-crossseed.js",
                    "REVIEWED-BLOCKED-CLEANER.md",
                    "production/v2/blocked_review.py",
                    "operator-tools/reconcile-seeding-categories.js",
                    "production/pim/release/shared/seed-category.js",
                    "production/v2/examples/post-import-categories.example.json",
                ):
                    self.assertIn(name, members)
                script = (
                    tar.extractfile(members["operator-tools/reconcile-seeding-categories.js"])
                    .read()
                    .decode()
                )
                self.assertIn("BACKUP_RECEIPT_REQUIRED", script)
                self.assertIn("POST_VERIFY_CHANGED", script)


if __name__ == "__main__":
    unittest.main()
