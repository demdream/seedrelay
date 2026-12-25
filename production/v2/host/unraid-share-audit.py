#!/usr/bin/env python3
"""Read-only preflight: compare V2 declared native backends with Unraid shares.

Allowed-for-new-writes and already-present-on-disk are deliberately different.
Run on the Unraid host after mounting or changing any array disk/share.
"""

import argparse
import json
import os
import re
from pathlib import Path


def share_policy(directory, name, disks):
    path = Path(directory) / (name + ".cfg")
    if not path.is_file():
        raise ValueError("SHARE_CONFIG_MISSING:" + name)
    values = {}
    for line in path.read_text(errors="replace").splitlines():
        k, sep, v = line.partition("=")
        if sep:
            values[k.strip()] = v.strip().strip('"').strip("\r")
    include = set(re.findall(r"disk\d+", values.get("shareInclude", "")))
    exclude = set(re.findall(r"disk\d+", values.get("shareExclude", "")))
    return {
        "new_allocation": sorted((disks & include if include else disks) - exclude),
        "excluded": sorted(exclude),
        "pools": sorted(
            {
                values.get("shareCachePool", ""),
                values.get("shareCachePool2", ""),
            }
            - {""}
        )
        if values.get("shareUseCache", "").lower() != "no"
        else [],
    }


def host_path(docker_path, mount_root):
    if not isinstance(docker_path, str) or not docker_path.startswith("/storage/"):
        raise ValueError("NATIVE_MOUNT_PATH")
    chunks = docker_path.split("/")
    if len(chunks) < 4 or not chunks[2] or any(s in ("", ".", "..") for s in chunks[3:]):
        raise ValueError("NATIVE_MOUNT_PATH")
    return Path(mount_root) / chunks[2] / Path(*chunks[3:])


def check(config, mount_root="/mnt", share_dir="/boot/config/shares", is_mount=os.path.ismount):
    root = Path(mount_root)
    disks = {
        p.name
        for p in root.glob("disk[0-9]*")
        if re.fullmatch(r"disk[0-9]+", p.name) and is_mount(p)
    }
    if not disks:
        raise ValueError("NO_MOUNTED_ARRAY_DISKS")
    native = set(config["native_roots"])
    output = {"mounted_disks": sorted(disks), "shares": {}, "ok": True}
    expected = set()
    required_mounts = set()
    pins = config["pins"]
    subjects = []
    for store in pins["stores"]:
        backends = store["backends"]
        if not backends:
            raise ValueError("EMPTY_STORE_BACKENDS")
        rels = [host_path(b["mediaRoot"], root).relative_to(root).parts[1:] for b in backends]
        if len(set(rels)) != 1:
            raise ValueError("MEDIA_BACKEND_RELATIVE_PATHS_DIFFER")
        rel = Path(*rels[0])
        share = rel.parts[0]
        subjects.append((share, rel, [b["mediaRoot"] for b in backends]))
        for b in backends:
            if Path(b["mediaRoot"]).parts[2] != Path(b["pinRoot"]).parts[2]:
                raise ValueError("PIN_OTHER_DISK")
    download_backends = pins.get("downloadBackends") or []
    if not download_backends:
        raise ValueError("EMPTY_DOWNLOAD_BACKENDS")
    download_rels = [host_path(d, root).relative_to(root).parts[1:] for d in download_backends]
    if len(set(download_rels)) != 1:
        raise ValueError("DOWNLOAD_BACKEND_RELATIVE_PATHS_DIFFER")
    downloads = Path(*download_rels[0])
    download_share = downloads.parts[0]
    subjects.append((download_share, downloads, download_backends))
    for share, rel, configured_paths in subjects:
        policy = share_policy(share_dir, share, disks)
        observed = {
            p.name
            for p in root.iterdir()
            if p.name not in ("user", "user0") and p.is_dir() and is_mount(p) and (p / rel).is_dir()
        }
        allowed = set(policy["new_allocation"])
        if share == download_share:
            allowed |= set(policy["pools"])
        needed = observed | allowed
        found = set()
        for name in configured_paths:
            resolved = host_path(name, root)
            label = resolved.relative_to(root).parts[0]
            if resolved.relative_to(root) != Path(label) / rel:
                raise ValueError("BACKEND_RELATIVE_PATH_DIFFERS")
            if not is_mount(root / label):
                raise ValueError("BACKEND_DISK_NOT_MOUNTED:" + label)
            found.add(label)
            required_mounts.add("/storage/" + label)
        missing = sorted(needed - found)
        key = str(rel)
        output["shares"][key] = {
            "new_allocation": sorted(allowed),
            "existing_data": sorted(observed),
            "required_backends": sorted(needed),
            "declared_backends": sorted(found),
            "missing": missing,
            "excluded_for_new_writes": policy["excluded"],
        }
        if missing:
            output["ok"] = False
        expected |= {"/storage/" + label for label in needed}
    output["missing_native_roots"] = sorted(expected - native)
    if output["missing_native_roots"]:
        output["ok"] = False
    return output


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--mount-root", default="/mnt")
    parser.add_argument("--shares", default="/boot/config/shares")
    args = parser.parse_args()
    try:
        result = check(json.loads(Path(args.config).read_text()), args.mount_root, args.shares)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        raise SystemExit(0 if result["ok"] else 2)
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
