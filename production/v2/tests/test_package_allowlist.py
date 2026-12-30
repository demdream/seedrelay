"""M2 regression tests: V2 package builder and .dockerignore strict allowlists."""

import fnmatch
import hashlib
import importlib.util
import json
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "production/v2/package.py"
DOCKERIGNORE = ROOT / ".dockerignore"


def _load_package():
    spec = importlib.util.spec_from_file_location("v2_package_allowlist_test", PACKAGE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _dockerignore_is_ignored(patterns: list[str], rel_path: str) -> bool:
    ignored = False
    for raw in patterns:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        neg = line.startswith("!")
        pat = line[1:] if neg else line
        pat = pat.lstrip("/")
        matched = False
        if pat == "*":
            matched = True
        elif pat.endswith("/"):
            matched = rel_path == pat.rstrip("/") or rel_path.startswith(pat)
        elif "/" not in pat:
            matched = fnmatch.fnmatch(Path(rel_path).name, pat) or fnmatch.fnmatch(rel_path, pat)
        else:
            # Handle ** segments for deterministic pattern check
            regex_parts = pat.split("**/")
            if len(regex_parts) == 2 and not regex_parts[0]:
                suffix = regex_parts[1]
                matched = any(
                    fnmatch.fnmatch("/".join(Path(rel_path).parts[i:]), suffix)
                    for i in range(len(Path(rel_path).parts))
                )
            else:
                matched = fnmatch.fnmatch(rel_path, pat)
        if matched:
            ignored = not neg
    return ignored


class PackageAllowlistTests(unittest.TestCase):
    def _clone_allowlisted_tree(self, dest_root: Path):
        package = _load_package()
        for src_rel in (
            "Dockerfile",
            ".dockerignore",
            "LICENSE",
            "README.md",
            "production/cleaner/cleaner.py",
            "production/pim/release/bin/import-hook.sh",
            "production/pim/tools/reconcile-seeding-categories.js",
            "docs/v2-deployment.md",
            "docs/v2-unraid-notifications.md",
            "docs/v2-portable-configuration.md",
            "docs/v2-module-settings.md",
            "docs/v2-reviewed-blocked-cleaner.md",
            "docs/v2-post-import-seeding-category.md",
            "docs/v2-late-crossseed.md",
            "docs/v2-worker-architecture.md",
            "docs/v2-cleaner-contract-20261203.md",
        ):
            src = ROOT / src_rel
            dst = dest_root / src_rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        for dir_rel in ("production/pim/release", "production/v2"):
            shutil.copytree(
                ROOT / dir_rel,
                dest_root / dir_rel,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"),
                dirs_exist_ok=True,
            )
        return package

    def test_unexpected_files_env_backups_and_extra_symlinks_are_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_root = tmp_path / "repo"
            package = self._clone_allowlisted_tree(fake_root)

            # Inject local secrets, backups, unexpected files, and a dangling/external symlink
            (fake_root / "production/v2/.env").write_text("SECRET=should_never_ship\n")
            (fake_root / "production/v2/.env.local").write_text("TOKEN=secret\n")
            (fake_root / "production/v2/config.json").write_text('{"secret":"nope"}')
            (fake_root / "production/v2/service.py.bak").write_text("# backup")
            (fake_root / "production/v2/unexpected-notes.txt").write_text("private note")
            (fake_root / "production/pim/release/shared/debug.tmp").write_text("scratch")
            (fake_root / "production/v2/evil_symlink.py").symlink_to("/etc/passwd")

            out1 = tmp_path / "out1"
            out2 = tmp_path / "out2"
            out1.mkdir()
            out2.mkdir()
            archive1 = package.build(out1, root=fake_root)
            archive2 = package.build(out2, root=fake_root)

            # Reproducible byte-for-byte archive
            self.assertEqual(archive1.read_bytes(), archive2.read_bytes())
            self.assertEqual((out1 / "SHA256SUMS").read_text(), (out2 / "SHA256SUMS").read_text())

            stage = out1 / f"seedrelay-{package.VERSION}"
            manifest = json.loads((stage / "SHA256SUMS.json").read_text())

            with tarfile.open(archive1) as tar:
                members = tar.getmembers()
                names = [m.name.split("/", 1)[1] for m in members]
                self.assertTrue(all(m.isreg() and not m.issym() for m in members))

            for forbidden in (
                "production/v2/.env",
                "production/v2/.env.local",
                "production/v2/config.json",
                "production/v2/service.py.bak",
                "production/v2/unexpected-notes.txt",
                "production/pim/release/shared/debug.tmp",
                "production/v2/evil_symlink.py",
                "production/v2/examples/tower-share-topology.json",
            ):
                self.assertNotIn(forbidden, names)
                self.assertNotIn(forbidden, manifest)
                self.assertFalse((stage / forbidden).exists())

            # Manifest matches every packaged file
            self.assertIn("SHA256SUMS.json", names)
            for rel, digest in manifest.items():
                self.assertEqual(
                    hashlib.sha256((stage / rel).read_bytes()).hexdigest(),
                    digest,
                )

    def test_symlink_replacing_allowlisted_source_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_root = tmp_path / "repo"
            package = self._clone_allowlisted_tree(fake_root)

            target = tmp_path / "outside.py"
            target.write_text("print('outside')\n")
            allowlisted = fake_root / "production/v2/service.py"
            allowlisted.unlink()
            allowlisted.symlink_to(target)

            out = tmp_path / "out"
            out.mkdir()
            with self.assertRaises(ValueError):
                package.build(out, root=fake_root)

    def test_dockerignore_uses_explicit_allowlist_and_blocks_local_files(self):
        lines = DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
        non_comment = [
            line.strip() for line in lines if line.strip() and not line.strip().startswith("#")
        ]
        self.assertGreater(len(non_comment), 0)
        self.assertEqual(
            non_comment[0],
            "*",
            ".dockerignore must start with '*' allowlist baseline",
        )

        # Must ignore secrets, backups, unexpected scripts, tests, and local directories
        for ignored_path in (
            ".env",
            ".env.local",
            "production/v2/.env",
            "production/v2/config.json",
            "production/v2/service.py.bak",
            "production/v2/unexpected.py",
            "production/v2/examples/tower-share-topology.json",
            "production/v2/tests/test_v2.py",
            "production/pim/release/tools/release.py",
            "production/pim/release/worker/main.js",
            ".git/config",
            ".venv/bin/python",
            "build/v2/seedrelay.tar",
            "local/notes.txt",
            "validation/report.md",
            "production/v2/__pycache__/service.cpython-314.pyc",
        ):
            self.assertTrue(
                _dockerignore_is_ignored(lines, ignored_path),
                f"Expected .dockerignore to ignore {ignored_path}",
            )

        # Must include all files required by Dockerfile and Dockerfile.audit
        for required_path in (
            "LICENSE",
            "production/cleaner/cleaner.py",
            "production/pim/release/VERSION",
            "production/pim/release/runtime/radarr/active-core.js",
            "production/pim/release/shared/pin-policy.js",
            "production/pim/release/worker/engine.js",
            "production/pim/release/worker/queue.js",
            "production/v2/backend.py",
            "production/v2/blocked_review.py",
            "production/v2/cleaning.py",
            "production/v2/configuration.py",
            "production/v2/logging_v2.py",
            "production/v2/manifest.py",
            "production/v2/notifications.py",
            "production/v2/package.py",
            "production/v2/retention.py",
            "production/v2/service.py",
            "production/v2/late-crossseed.js",
            "production/v2/logger.js",
            "production/v2/qbit-config.js",
            "production/v2/tick.js",
            "pyproject.toml",
            "src/seedrelay/main.py",
            "src/seedrelay/clients/qbittorrent.py",
            "docker/entrypoint.sh",
        ):
            self.assertFalse(
                _dockerignore_is_ignored(lines, required_path),
                f"Expected .dockerignore to allow {required_path}",
            )


if __name__ == "__main__":
    unittest.main()
