#!/usr/bin/env python3
"""Allowlisted, deterministic single-container source bundle. Never uploads."""

import argparse
import hashlib
import io
import json
import os
import stat
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VERSION = "2.0.0-beta.2"

ALLOWLIST = (
    ("production/pim/release/VERSION", "production/pim/release/VERSION"),
    (
        "production/pim/release/runtime/radarr/active-core.js",
        "production/pim/release/runtime/radarr/active-core.js",
    ),
    (
        "production/pim/release/runtime/radarr/paths.js",
        "production/pim/release/runtime/radarr/paths.js",
    ),
    (
        "production/pim/release/runtime/radarr/pin-policy.js",
        "production/pim/release/runtime/radarr/pin-policy.js",
    ),
    (
        "production/pim/release/runtime/sonarr/active-core-v2.1.js",
        "production/pim/release/runtime/sonarr/active-core-v2.1.js",
    ),
    (
        "production/pim/release/runtime/sonarr/active-core.js",
        "production/pim/release/runtime/sonarr/active-core.js",
    ),
    (
        "production/pim/release/runtime/sonarr/paths.js",
        "production/pim/release/runtime/sonarr/paths.js",
    ),
    (
        "production/pim/release/runtime/sonarr/pin-policy.js",
        "production/pim/release/runtime/sonarr/pin-policy.js",
    ),
    (
        "production/pim/release/runtime/sonarr/sonarr-batch-v2.1.js",
        "production/pim/release/runtime/sonarr/sonarr-batch-v2.1.js",
    ),
    ("production/pim/release/shared/durable.js", "production/pim/release/shared/durable.js"),
    (
        "production/pim/release/shared/late-crossseed.js",
        "production/pim/release/shared/late-crossseed.js",
    ),
    (
        "production/pim/release/shared/missing-reference.js",
        "production/pim/release/shared/missing-reference.js",
    ),
    ("production/pim/release/shared/paths.js", "production/pim/release/shared/paths.js"),
    (
        "production/pim/release/shared/pin-migration.js",
        "production/pim/release/shared/pin-migration.js",
    ),
    ("production/pim/release/shared/pin-policy.js", "production/pim/release/shared/pin-policy.js"),
    (
        "production/pim/release/shared/qbit-client.js",
        "production/pim/release/shared/qbit-client.js",
    ),
    (
        "production/pim/release/shared/qbit-structure.js",
        "production/pim/release/shared/qbit-structure.js",
    ),
    ("production/pim/release/shared/recheck.js", "production/pim/release/shared/recheck.js"),
    ("production/pim/release/shared/references.js", "production/pim/release/shared/references.js"),
    (
        "production/pim/release/shared/seed-category.js",
        "production/pim/release/shared/seed-category.js",
    ),
    (
        "production/pim/release/shared/sonarr-history.js",
        "production/pim/release/shared/sonarr-history.js",
    ),
    (
        "production/pim/release/shared/storage-capability.js",
        "production/pim/release/shared/storage-capability.js",
    ),
    ("production/pim/release/worker/engine.js", "production/pim/release/worker/engine.js"),
    ("production/pim/release/worker/queue.js", "production/pim/release/worker/queue.js"),
    ("production/v2/.env.example", "production/v2/.env.example"),
    ("production/v2/backend.py", "production/v2/backend.py"),
    ("production/v2/blocked_review.py", "production/v2/blocked_review.py"),
    ("production/v2/cleaning.py", "production/v2/cleaning.py"),
    ("production/v2/compose.physical.example.yml", "production/v2/compose.physical.example.yml"),
    ("production/v2/compose.yml", "production/v2/compose.yml"),
    ("production/v2/config.example.json", "production/v2/config.example.json"),
    ("production/v2/configuration.py", "production/v2/configuration.py"),
    (
        "production/v2/examples/post-import-categories.example.json",
        "production/v2/examples/post-import-categories.example.json",
    ),
    (
        "production/v2/examples/topology.example.json",
        "production/v2/examples/topology.example.json",
    ),
    ("production/v2/host/unraid-notify-relay.py", "production/v2/host/unraid-notify-relay.py"),
    ("production/v2/host/unraid-share-audit.py", "production/v2/host/unraid-share-audit.py"),
    ("production/v2/late-crossseed.js", "production/v2/late-crossseed.js"),
    ("production/v2/logger.js", "production/v2/logger.js"),
    ("production/v2/logging_v2.py", "production/v2/logging_v2.py"),
    ("production/v2/manifest.py", "production/v2/manifest.py"),
    ("production/v2/notifications.py", "production/v2/notifications.py"),
    ("production/v2/package.py", "production/v2/package.py"),
    ("production/v2/qbit-config.js", "production/v2/qbit-config.js"),
    ("production/v2/retention.py", "production/v2/retention.py"),
    ("production/v2/seedrelay.xml", "production/v2/seedrelay.xml"),
    ("production/v2/service.py", "production/v2/service.py"),
    ("production/v2/tick.js", "production/v2/tick.js"),
    ("production/cleaner/cleaner.py", "production/cleaner/cleaner.py"),
    ("Dockerfile", "Dockerfile"),
    (".dockerignore", ".dockerignore"),
    ("LICENSE", "LICENSE"),
    ("README.md", "README.md"),
    ("production/pim/release/bin/import-hook.sh", "import-hook.sh"),
    ("docs/v2-deployment.md", "DEPLOYMENT.md"),
    ("docs/v2-unraid-notifications.md", "UNRAID-NOTIFICATIONS.md"),
    ("docs/v2-portable-configuration.md", "PORTABLE-CONFIG.md"),
    ("docs/v2-module-settings.md", "MODULE-SETTINGS.md"),
    ("docs/v2-reviewed-blocked-cleaner.md", "REVIEWED-BLOCKED-CLEANER.md"),
    ("docs/v2-post-import-seeding-category.md", "PIM-POSTIMPORT.md"),
    ("docs/v2-late-crossseed.md", "LATE-CROSSSEED.md"),
    ("docs/v2-worker-architecture.md", "WORKER-ARCHITECTURE.md"),
    ("docs/v2-cleaner-contract-20261203.md", "CLEANER-CONTRACT.md"),
    (
        "production/pim/tools/reconcile-seeding-categories.js",
        "operator-tools/reconcile-seeding-categories.js",
    ),
)


def _validated_regular_source(source_root: Path, rel_path: str) -> Path:
    parts = Path(rel_path).parts
    if Path(rel_path).is_absolute() or ".." in parts:
        raise ValueError(f"Unsafe relative source path: {rel_path}")
    cur = source_root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlink refused in package source: {rel_path}")
    if not cur.exists():
        raise ValueError(f"Missing allowlisted source file: {rel_path}")
    st = os.lstat(cur)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Non-regular file refused in package source: {rel_path}")
    return cur


def build(output, root=None):
    source_root = ROOT if root is None else Path(root)
    if source_root.is_symlink() or not source_root.is_dir():
        raise ValueError(f"Invalid package source root: {source_root}")

    output = Path(output)
    stage = output / ("seedrelay-" + VERSION)
    stage.mkdir(parents=True, exist_ok=False)

    expected_dsts = set()
    for src_rel, dst_rel in ALLOWLIST:
        if dst_rel in expected_dsts or Path(dst_rel).is_absolute() or ".." in Path(dst_rel).parts:
            raise ValueError(f"Invalid allowlist destination: {dst_rel}")
        expected_dsts.add(dst_rel)
        src = _validated_regular_source(source_root, src_rel)
        dst = stage / dst_rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
        dst.chmod(0o755 if dst.suffix == ".sh" else 0o644)

    staged_files = []
    for p in sorted(stage.rglob("*")):
        if p.is_symlink():
            raise ValueError(f"Symlink refused in staged bundle: {p.relative_to(stage)}")
        st = os.lstat(p)
        if stat.S_ISDIR(st.st_mode):
            continue
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Non-regular file refused in staged bundle: {p.relative_to(stage)}")
        rel = str(p.relative_to(stage))
        if rel not in expected_dsts:
            raise ValueError(f"Unexpected file in staged bundle: {rel}")
        staged_files.append(rel)

    if set(staged_files) != expected_dsts:
        raise ValueError("Staged bundle inventory does not match allowlist")

    (stage / "SHA256SUMS.json").write_text(
        json.dumps(
            {
                rel: hashlib.sha256((stage / rel).read_bytes()).hexdigest()
                for rel in sorted(staged_files)
            },
            sort_keys=True,
            indent=2,
        )
        + "\n"
    )
    expected_tar_files = set(staged_files) | {"SHA256SUMS.json"}

    archive = output / (stage.name + ".tar")
    with tarfile.open(archive, "w", format=tarfile.USTAR_FORMAT) as tar:
        for p in sorted(stage.rglob("*")):
            if p.is_symlink():
                raise ValueError(f"Symlink refused during archive creation: {p}")
            st = os.lstat(p)
            if stat.S_ISDIR(st.st_mode):
                continue
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Non-regular file refused during archive creation: {p}")
            rel = str(p.relative_to(stage))
            if rel not in expected_tar_files:
                raise ValueError(f"Unexpected file during archive creation: {rel}")
            raw = p.read_bytes()
            info = tarfile.TarInfo(stage.name + "/" + rel)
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
