"""Explicit review of historical PIM BLOCKED jobs for SeedRelay V2 Cleaner.

A reviewed job is *not* DONE. An operator-owned, immutable-evidence ledger
only allows Cleaner to proceed past its historical block when ALL event
hashes are excluded from deletion. New/changed jobs fail closed.
"""

import hashlib
import json
import os
import re
import stat
from pathlib import Path

from backend import engine

ALLOWED_BLOCK_REASONS = frozenset(
    ("ARR_HTTP_404", "CURRENT_EVENT_NOT_UNIQUE", "MULTIPLE_SOURCE_DIRECTORIES")
)
ID = re.compile(r"[a-f0-9]{64}\Z")
TORRENT_HASH = re.compile(rb"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
EVENT = re.compile(r"sonarr-([a-f0-9]{64})\.import\Z")


def checked_file(path, code, limit=1024 * 1024):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        raise engine.Block(code) from None
    try:
        st = os.fstat(fd)
        engine.check(stat.S_ISREG(st.st_mode) and st.st_size <= limit, code)
        chunks = []
        remaining = limit + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except OSError:
        raise engine.Block(code) from None
    finally:
        os.close(fd)
    engine.check(len(raw) <= limit, code)
    return raw


def review_job(job, raw, jobfile, queue, pim, reviewed, keep_hashes):
    engine.check(
        job.get("app") == "sonarr" and job.get("reason") in ALLOWED_BLOCK_REASONS,
        "PIM_BLOCKED_UNREVIEWED",
    )
    engine.check(
        job.get("completed") == [] and type(job.get("attempts")) is int and job["attempts"] > 0,
        "PIM_BLOCKED_PARTIAL",
    )
    jobid = job.get("id")
    engine.check(type(jobid) is str and ID.fullmatch(jobid) is not None, "PIM_BLOCKED_UNREVIEWED")
    record = reviewed.get(jobid)
    engine.check(
        type(jobid) is str
        and ID.fullmatch(jobid) is not None
        and jobfile.name == jobid + ".json"
        and type(record) is dict
        and set(record) == {"sha256", "hashes"},
        "PIM_BLOCKED_UNREVIEWED",
    )
    engine.check(
        record["sha256"] == hashlib.sha256(raw).hexdigest(),
        "PIM_BLOCKED_CHANGED",
    )
    events = job.get("events")
    engine.check(
        type(events) is list
        and bool(events)
        and events == job.get("batch")
        and all(type(name) is str for name in events)
        and len(set(events)) == len(events),
        "PIM_BLOCKED_EVIDENCE",
    )
    hashes = set()
    for name in events:
        match = EVENT.fullmatch(name)
        engine.check(match is not None, "PIM_BLOCKED_EVENT_NAME")
        raw = checked_file(queue / "events" / name, "PIM_BLOCKED_EVENT_MISSING")
        engine.check(
            hashlib.sha256(raw).hexdigest() == match.group(1),
            "PIM_BLOCKED_EVENT_CHANGED",
        )
        values = [
            line.partition(b"=")[2].strip().lower()
            for line in raw.splitlines()
            if line.startswith(b"sonarr_download_id=")
        ]
        engine.check(
            len(values) == 1 and TORRENT_HASH.fullmatch(values[0]) is not None,
            "PIM_BLOCKED_HASH_INVALID",
        )
        hashes.add(values[0].decode("ascii"))
    engine.check(
        type(record["hashes"]) is list
        and all(type(h) is str for h in record["hashes"])
        and sorted(hashes) == record["hashes"]
        and hashes.issubset(keep_hashes),
        "PIM_BLOCKED_UNPROTECTED",
    )
    txid = job.get("txId")
    engine.check(
        type(txid) is str and ID.fullmatch(txid) is not None,
        "PIM_BLOCKED_TXID",
    )
    for folder in (
        pim / "sonarr" / "state" / "transactions",
        pim / "sonarr" / "state" / "transactions-v2",
        pim / "sonarr" / "state" / "batches",
        pim / "sonarr" / "state" / "pin-migrations",
    ):
        if folder.is_dir():
            engine.check(
                not any(txid in transaction.name for transaction in folder.rglob("*.json")),
                "PIM_BLOCKED_HAS_TX",
            )


def check_queue(config):
    state = Path(config["state"])
    queue = state / "queue"
    pim = state / "pim"
    engine.check((queue / "jobs").is_dir() and (queue / "events").is_dir(), "QUEUE_MISSING")
    ledger = state / "cleaner" / "reviewed-blocked-jobs.json"
    if ledger.exists() or ledger.is_symlink():
        raw = checked_file(ledger, "PIM_REVIEW_SCHEMA", limit=128 * 1024)
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise engine.Block("PIM_REVIEW_SCHEMA") from None
        engine.check(
            type(data) is dict
            and set(data) == {"schema", "jobs"}
            and data["schema"] == 1
            and type(data["jobs"]) is dict,
            "PIM_REVIEW_SCHEMA",
        )
        reviewed = data["jobs"]
    else:
        reviewed = {}

    protected = set(config["cleaner"]["keep_hashes"])
    owned = set()
    for file in (queue / "jobs").glob("*.json"):
        raw = checked_file(file, "PIM_JOB_UNREADABLE")
        try:
            job = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise engine.Block("PIM_JOB_UNREADABLE") from None
        engine.check(
            type(job) is dict
            and type(job.get("id")) is str
            and ID.fullmatch(job["id"]) is not None
            and file.name == job["id"] + ".json",
            "PIM_JOB_CORRUPT",
        )
        if job.get("state") == "BLOCKED":
            review_job(job, raw, file, queue, pim, reviewed, protected)
        else:
            engine.check(job.get("state") == "DONE", "PIM_QUEUE_NOT_DRAINED")
        events = job.get("events")
        engine.check(
            type(events) is list and all(type(e) is str for e in events),
            "PIM_JOB_EVENTS_INVALID",
        )
        owned.update(events)
    engine.check(
        all(file.name in owned for file in (queue / "events").glob("*.import")),
        "PIM_IMPORT_PENDING",
    )
    for app in ("radarr", "sonarr"):
        for folder in ("transactions", "transactions-v2", "batches", "pin-migrations"):
            for file in (pim / app / "state" / folder).glob("*.json"):
                try:
                    value = engine.read(file)
                except (ValueError, UnicodeDecodeError, OSError):
                    raise engine.Block("PIM_TRANSACTION_CORRUPT") from None
                engine.check(isinstance(value, dict), "PIM_TRANSACTION_CORRUPT")
                engine.check(
                    value.get("phase") in ("done", "committed", "rolled-back")
                    and not value.get("rollbackErrors"),
                    "PIM_TRANSACTION_OPEN",
                )
