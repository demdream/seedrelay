#!/usr/bin/env python3
"""Optional Unraid host relay. Cron runs this; Docker never runs host commands."""

import argparse
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

NATIVE_NOTIFY = "/usr/local/emhttp/webGui/scripts/notify"
NAME = re.compile(
    r"(?:cleaner-[0-9]{4}-[0-9]{2}-[0-9]{2}|critical-(?:[0-9a-f]{16}|[0-9]{1,24}))\.json\Z"
)


def _relay_log(event: str, *, level: str = "INFO", **fields) -> None:
    record = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",  # noqa: UP017
        "level": level,
        "component": "host-relay",
        "event": event,
        **fields,
    }
    stream = sys.stderr if level in ("WARN", "ERROR") else sys.stdout
    stream.write(json.dumps(record, sort_keys=True) + "\n")
    stream.flush()


def read_notice(p):
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        s = os.fstat(fd)
        if not stat.S_ISREG(s.st_mode) or s.st_size > 8192:
            raise ValueError("INVALID_NOTIFICATION_FILE")
        with os.fdopen(fd, "r", encoding="utf8") as f:
            data = json.load(f)
            fd = -1
    finally:
        if fd != -1:
            os.close(fd)
    if (
        not isinstance(data, dict)
        or set(data) != {"schema", "severity", "subject", "description", "message", "created_at"}
        or data["schema"] != 1
    ):
        raise ValueError("NOTIFICATION_SCHEMA")
    if data["severity"] not in ("normal", "warning", "alert"):
        raise ValueError("NOTIFICATION_SEVERITY")
    for key, maximum in (("subject", 180), ("description", 180), ("message", 3500)):
        value = data[key]
        if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
            raise ValueError("NOTIFICATION_TEXT")
    return data


def drain(spool, runner=subprocess.run):
    spool = Path(spool)
    if spool.is_symlink() or not spool.is_dir():
        raise ValueError("NOTIFICATION_SPOOL_INVALID")
    folders = {}
    for item in ("pending", "processing", "sent", "failed"):
        path = spool / item
        if path.is_symlink():
            raise ValueError("NOTIFICATION_FOLDER_SYMLINK")
        path.mkdir(mode=0o700, exist_ok=True)
        folders[item] = path
    lock = os.open(spool / "relay.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    counts = {"sent": 0, "failed": 0, "uncertain": len(list(folders["processing"].iterdir()))}
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for item in sorted(folders["pending"].iterdir()):
            if not NAME.fullmatch(item.name) or not item.is_file() or item.is_symlink():
                continue
            dest = folders["processing"] / item.name
            os.replace(item, dest)  # Claim before delivery: no automatic resend.
            try:
                payload = read_notice(dest)
                args = [
                    NATIVE_NOTIFY,
                    "-e",
                    "SeedRelay",
                    "-s",
                    payload["subject"],
                    "-d",
                    payload["description"],
                    "-i",
                    payload["severity"] + " 4",
                    "-m",
                    payload["message"],
                    "-b",
                    "add",
                ]
                proc = runner(args, capture_output=True, timeout=30, check=False)
                success = proc.returncode == 0
            except (ValueError, OSError, UnicodeError, subprocess.SubprocessError):
                success = False
            os.replace(dest, folders["sent" if success else "failed"] / item.name)
            counts["sent" if success else "failed"] += 1
            _relay_log(
                "notification_delivered" if success else "notification_delivery_failed",
                level="INFO" if success else "ERROR",
                notice=item.name,
                severity=payload["severity"] if "payload" in locals() else "unknown",
            )
    finally:
        os.close(lock)
    if counts["uncertain"]:
        _relay_log("notification_uncertain", level="WARN", uncertain=counts["uncertain"])
    return counts


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--spool", required=True)
    args = p.parse_args()
    try:
        result = drain(args.spool)
        if any(result.values()):
            _relay_log("relay_drain_summary", **result)
        if result["failed"] or result["uncertain"]:
            raise SystemExit(2)
    except (OSError, ValueError, BlockingIOError) as e:
        _relay_log("relay_error", level="ERROR", error=type(e).__name__)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
