"""Read-only Docker namespace proof. Intended to run on the Docker host.

This command never mounts, chmods, creates, copies, deletes or rechecks anything.
Container inspect output (which may include credentials) is never printed.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys


def within(value: str, root: str) -> bool:
    return value == root or value.startswith(root + "/")


def clean(value: str) -> str:
    if not isinstance(value, str) or not value.startswith("/") or value == "/":
        raise ValueError("path")
    if any(p in {"", ".", ".."} for p in value.split("/")[1:]) or any(ord(c) < 32 for c in value):
        raise ValueError("path")
    return value


def canonical_alias(value: str) -> str:
    value = os.path.realpath(value)
    return '/mnt/user' + value[len('/mnt/user0'):] if value == '/mnt/user0' or value.startswith('/mnt/user0/') else value


def directory_identity(value):
    try:
        st = os.stat(value)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def ancestors(value):
    while True:
        yield value
        parent = os.path.dirname(value)
        if parent == value:
            break
        value = parent


def protected_directory_overlap(source, protected):
    # Directory-entry isolation only. A legitimate library hardlink may share
    # writable bytes; that is deliberately not a protected-directory exposure.
    source, protected = canonical_alias(source), canonical_alias(protected)
    if within(source, protected) or within(protected, source):
        return True
    a, b = directory_identity(source), directory_identity(protected)
    if a is not None and any(directory_identity(p) == a for p in ancestors(protected)):
        return True
    if b is not None and any(directory_identity(p) == b for p in ancestors(source)):
        return True
    return False


def docker(*args: str) -> str:
    return subprocess.run(["docker", *args], check=True, text=True, capture_output=True,
                          timeout=5).stdout


def prove(request: dict, run=docker) -> dict:
    root = clean(request["storeRoot"])
    host_root = clean(request["hostRoot"])
    selected = clean(request["path"])
    native_roots = request["nativeRoots"]
    if not isinstance(native_roots, list) or not native_roots:
        raise ValueError("physical roots required")
    physical_paths = []
    for native in native_roots:
        p = clean(native["hostPath"])
        st = os.stat(p)
        if os.path.realpath(p) != p or not os.path.isdir(p):
            raise ValueError("physical root alias")
        if str(st.st_dev) != native["device"] or str(st.st_ino) != native["inode"]:
            raise ValueError("physical root namespace mismatch")
        physical_paths.append(p)
    if request["kind"] == "directory":
        if selected != root:
            raise ValueError("root")
    elif request["kind"] == "file":
        if not re.fullmatch(re.escape(root) + r"/\.pim-seed-[a-f0-9]{24}\.keep", selected):
            raise ValueError("pin")
    else:
        raise ValueError("kind")
    if not re.fullmatch(r"[0-9]+:[0-9]+", request["qbitUser"]):
        raise ValueError("qbit process UID/GID must be configured explicitly")
    arrs = request["arrContainers"]
    if not isinstance(arrs, list) or len(arrs) != 2 or len(set(arrs)) != 2:
        raise ValueError("both Arr containers are required")
    names = [request["qbitContainer"], *arrs]
    if len(set(names)) != 3 or any(not isinstance(n, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", n) for n in names):
        raise ValueError("container")
    containers = json.loads(run("inspect", *names))
    if len(containers) != 3 or any(not c["State"]["Running"] for c in containers):
        raise ValueError("containers")
    qbit, *arr_containers = containers
    mounts = [m for m in qbit["Mounts"] if within(selected, m["Destination"].rstrip("/") or "/")]
    if not mounts:
        raise ValueError("qbit mount missing")
    mount = max(mounts, key=lambda m: len(m["Destination"]))
    host_path = host_root + selected[len(root):]
    actual = mount["Source"].rstrip("/") + selected[len(mount["Destination"].rstrip("/")):]
    if mount["RW"] or os.path.realpath(actual) != os.path.realpath(host_path):
        raise ValueError("qbit mapping not read-only or wrong source")
    for c in arr_containers:
        hc = c["HostConfig"]
        if (hc.get("Privileged") or hc.get("PidMode") == "host" or hc.get("VolumesFrom")
                or hc.get("Devices") or hc.get("DeviceRequests")):
            raise ValueError("Arr isolation cannot be proven")
        if any(cap not in {"", "CHOWN", "DAC_OVERRIDE", "FOWNER"} for cap in (hc.get("CapAdd") or [])):
            raise ValueError("Arr capabilities")
        for m in c["Mounts"]:
            source = os.path.realpath(m["Source"])
            if source == "/" or any(protected_directory_overlap(source, r) for r in [host_root, *physical_paths]):
                raise ValueError("Arr can access pins")
            if (m["Destination"].endswith("docker.sock") or
                    any(within(os.path.realpath(s), source) for s in ("/run/docker.sock", "/var/run/docker.sock"))):
                raise ValueError("Arr has Docker access")
    # Do not mistake a root-owned container supervisor for the qBittorrent
    # daemon. Verify both effective and filesystem UID/GID of the one daemon.
    daemon_script = (
        "for f in /proc/[0-9]*/status; do "
        "awk '/^Name:/{n=$2} /^Uid:/{u=$3;fu=$5} /^Gid:/{g=$3;fg=$5} "
        "END {if(n==\"qbittorrent-nox\" || n==\"qbittorrent\") print u \":\" g \":\" fu \":\" fg}' "
        '"$f" 2>/dev/null; done'
    )
    daemon = run("exec", "--user", request["qbitUser"], qbit["Id"], "sh", "-c", daemon_script).strip()
    if daemon != request["qbitUser"] + ":" + request["qbitUser"]:
        raise ValueError("qbit daemon UID/GID not uniquely verified")
    # Fixed shell code; paths are positional arguments, never interpolated code.
    script = ('set -eu; if [ "$2" = directory ]; then test -d "$1"; test -r "$1"; test -x "$1"; '
              'else test -f "$1"; test ! -L "$1"; test -r "$1"; '
              'dd if="$1" of=/dev/null bs=1 count=1 2>/dev/null; fi; '
              'stat -L -c "%d|%i|%s" "$1"')
    observed = run("exec", "--user", request["qbitUser"], qbit["Id"], "sh", "-c", script,
                   "pim-probe", selected, request["kind"]).strip().split("|")
    if len(observed) != 3 or any(not v.isdigit() for v in observed):
        raise ValueError("stat")
    # Bind the observation to the running container instances inspected above.
    after = json.loads(run("inspect", *[c["Id"] for c in containers]))
    if len(after) != len(containers):
        raise ValueError("container changed during proof")
    for old, new in zip(containers, after):
        if (not new["State"]["Running"] or old["Id"] != new["Id"] or
                old["State"].get("StartedAt") != new["State"].get("StartedAt") or
                old["Mounts"] != new["Mounts"] or old["HostConfig"] != new["HostConfig"]):
            raise ValueError("container changed during proof")
    return {"schemaVersion": 1, "path": selected, "arrUnexposed": True, "qbitReadOnly": True,
            "readable": True, "device": observed[0], "inode": observed[1], "size": observed[2]}


if __name__ == "__main__":
    try:
        request = json.loads(sys.stdin.read(16385))
        print(json.dumps(prove(request)))
    except Exception:
        # Do not echo inspect output, shell diagnostics, paths or credentials.
        print("namespace proof failed", file=sys.stderr)
        raise SystemExit(1)
