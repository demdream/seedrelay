#!/usr/bin/env python3
"""Allowlisted, deterministic single-container source bundle. Never uploads."""

import argparse
import hashlib
import io
import json
import shutil
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VERSION = "2.0.0-beta.1"


def build(output):
    output = Path(output)
    stage = output / ("seedrelay-" + VERSION)
    stage.mkdir(parents=True, exist_ok=False)
    for source in ("production/pim/release", "production/v2"):
        shutil.copytree(
            ROOT / source,
            stage / source,
            ignore=shutil.ignore_patterns(
                "__pycache__", "*.pyc", "tests", "tower-share-topology.json"
            ),
        )
    # No automatic host install, broker or Docker CLI. Optional Unraid relay is packaged separately.
    release = stage / "production/pim/release"
    shutil.rmtree(release / "tools")
    shutil.rmtree(release / "bin")
    (release / "worker/main.js").unlink()
    (release / "manifest.json").unlink()
    (stage / "production/cleaner").mkdir()
    shutil.copy2(ROOT / "production/cleaner/cleaner.py", stage / "production/cleaner/cleaner.py")
    for name in ("Dockerfile", ".dockerignore", "LICENSE", "README.md"):
        shutil.copy2(ROOT / name, stage / name)
    shutil.copy2(ROOT / "production/pim/release/bin/import-hook.sh", stage / "import-hook.sh")
    shutil.copy2(ROOT / "docs/v2-deployment.md", stage / "DEPLOYMENT.md")
    shutil.copy2(ROOT / "docs/v2-unraid-notifications.md", stage / "UNRAID-NOTIFICATIONS.md")
    shutil.copy2(ROOT / "docs/v2-portable-configuration.md", stage / "PORTABLE-CONFIG.md")
    shutil.copy2(ROOT / "docs/v2-module-settings.md", stage / "MODULE-SETTINGS.md")
    shutil.copy2(
        ROOT / "docs/v2-reviewed-blocked-cleaner.md",
        stage / "REVIEWED-BLOCKED-CLEANER.md",
    )
    shutil.copy2(
        ROOT / "docs/v2-post-import-seeding-category.md",
        stage / "PIM-POSTIMPORT.md",
    )
    shutil.copy2(ROOT / "docs/v2-late-crossseed.md", stage / "LATE-CROSSSEED.md")
    shutil.copy2(ROOT / "docs/v2-worker-architecture.md", stage / "WORKER-ARCHITECTURE.md")
    shutil.copy2(ROOT / "docs/v2-cleaner-contract-20261203.md", stage / "CLEANER-CONTRACT.md")
    (stage / "operator-tools").mkdir()
    shutil.copy2(
        ROOT / "production/pim/tools/reconcile-seeding-categories.js",
        stage / "operator-tools/reconcile-seeding-categories.js",
    )
    (stage / "SHA256SUMS.json").write_text(
        json.dumps(
            {
                str(p.relative_to(stage)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(stage.rglob("*"))
                if p.is_file()
            },
            sort_keys=True,
            indent=2,
        )
        + "\n"
    )
    archive = output / (stage.name + ".tar")
    with tarfile.open(archive, "w", format=tarfile.USTAR_FORMAT) as tar:
        for p in sorted(stage.rglob("*")):
            if p.is_file():
                raw = p.read_bytes()
                info = tarfile.TarInfo(stage.name + "/" + str(p.relative_to(stage)))
                info.size = len(raw)
                info.mode = 0o755 if p.suffix == ".sh" else 0o644
                info.uid = info.gid = info.mtime = 0
                tar.addfile(info, io.BytesIO(raw))
    (output / "SHA256SUMS").write_text(
        hashlib.sha256(archive.read_bytes()).hexdigest() + "  " + archive.name + "\n"
    )
    return archive


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "build/v2")
    print(build(parser.parse_args().output))
