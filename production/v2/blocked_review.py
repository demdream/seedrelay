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
from configuration import Block as ConfigBlock
from configuration import absolute

ALLOWED_BLOCK_REASONS = frozenset(
    ("ARR_HTTP_404", "CURRENT_EVENT_NOT_UNIQUE", "MULTIPLE_SOURCE_DIRECTORIES")
)
ID = re.compile(r"[a-f0-9]{64}\Z")
DIGITS = re.compile(r"[0-9]+\Z")
TORRENT_HASH = re.compile(rb"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
TORRENT_HASH_STR = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
EVENT = re.compile(r"sonarr-([a-f0-9]{64})\.import\Z")
ANY_EVENT = re.compile(r"(radarr|sonarr)-([a-f0-9]{64})\.import\Z")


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


def _safe_event_path(value):
    engine.check(isinstance(value, str) and bool(value), "PIM_IMPORT_PENDING")
    try:
        return absolute(value)
    except ConfigBlock:
        raise engine.Block("PIM_IMPORT_PENDING") from None


def _parse_import_event(raw, filename):
    match = ANY_EVENT.fullmatch(filename)
    engine.check(match is not None, "PIM_IMPORT_PENDING")
    app, expected_sha = match.groups()
    engine.check(hashlib.sha256(raw).hexdigest() == expected_sha, "PIM_IMPORT_PENDING")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise engine.Block("PIM_IMPORT_PENDING") from None
    fields = {}
    other_prefix = "radarr_" if app == "sonarr" else "sonarr_"
    for line in text.splitlines():
        if not line:
            continue
        idx = line.find("=")
        engine.check(idx >= 1, "PIM_IMPORT_PENDING")
        key = line[:idx]
        engine.check(
            key.startswith(app + "_") and not key.startswith(other_prefix), "PIM_IMPORT_PENDING"
        )
        engine.check(key not in fields, "PIM_IMPORT_PENDING")
        fields[key] = line[idx + 1 :].rstrip("\r")
    engine.check(fields.get(app + "_eventtype") in ("Download", "Upgrade"), "PIM_IMPORT_PENDING")
    dl_id = fields.get(app + "_download_id", "").lower()
    engine.check(TORRENT_HASH_STR.fullmatch(dl_id) is not None, "PIM_IMPORT_PENDING")
    prefix = app + ("_episodefile_" if app == "sonarr" else "_moviefile_")
    sourcepath = _safe_event_path(fields.get(prefix + "sourcepath"))
    media_path = _safe_event_path(fields.get(prefix + "path"))
    if app == "radarr":
        movie_raw = fields.get("radarr_movie_id", "")
        engine.check(DIGITS.fullmatch(movie_raw) is not None, "PIM_IMPORT_PENDING")
        file_raw = fields.get("radarr_moviefile_id", "")
        if file_raw:
            engine.check(DIGITS.fullmatch(file_raw) is not None, "PIM_IMPORT_PENDING")
            file_id = int(file_raw)
        else:
            file_id = None
        return {
            "app": "radarr",
            "download_id": dl_id,
            "movie_id": int(movie_raw),
            "file_id": file_id,
            "sourcepath": sourcepath,
            "media_path": media_path,
        }
    series_raw = fields.get("sonarr_series_id", "")
    file_raw = fields.get("sonarr_episodefile_id", "")
    ep_raw = fields.get("sonarr_episodefile_episodeids", "")
    engine.check(
        DIGITS.fullmatch(series_raw) is not None
        and DIGITS.fullmatch(file_raw) is not None
        and bool(ep_raw.strip()),
        "PIM_IMPORT_PENDING",
    )
    episode_ids = set()
    for token in ep_raw.split(","):
        part = token.strip()
        engine.check(DIGITS.fullmatch(part) is not None, "PIM_IMPORT_PENDING")
        episode_ids.add(int(part))
    return {
        "app": "sonarr",
        "download_id": dl_id,
        "series_id": int(series_raw),
        "episode_ids": episode_ids,
        "file_id": int(file_raw),
        "sourcepath": sourcepath,
        "media_path": media_path,
    }


def _journal_scope(journal):
    hashes = set()
    radarr_movie_ids = set()
    sonarr_series_ids = set()
    sonarr_episode_ids = set()
    file_ids = set()
    paths = set()
    for group in journal.get("groups") or ():
        hashes.update(group.get("hashes") or ())
        for node in group.get("nodes") or ():
            hashes.update(node.get("hashes") or ())
            for alias in node.get("aliases") or ():
                if isinstance(alias.get("path"), str):
                    paths.add(os.path.normpath(alias["path"]))
            for link in node.get("links") or ():
                if isinstance(link.get("path"), str):
                    paths.add(os.path.normpath(link["path"]))
            for media in node.get("media") or ():
                app = media.get("app")
                if app == "radarr" and type(media.get("entity")) is int:
                    radarr_movie_ids.add(media["entity"])
                elif app == "sonarr" and type(media.get("entity")) is int:
                    sonarr_episode_ids.add(media["entity"])
                if app in ("radarr", "sonarr") and type(media.get("file")) is int:
                    file_ids.add((app, media["file"]))
                for key in ("native", "path"):
                    if isinstance(media.get(key), str):
                        paths.add(os.path.normpath(media[key]))
            for guard in node.get("guards") or ():
                data = guard.get("data") or {}
                app = data.get("app")
                if app == "radarr":
                    if type(data.get("entityId")) is int:
                        radarr_movie_ids.add(data["entityId"])
                    if type(data.get("fileId")) is int:
                        file_ids.add(("radarr", data["fileId"]))
                elif app == "sonarr":
                    if type(data.get("entityId")) is int:
                        sonarr_series_ids.add(data["entityId"])
                    for eid in data.get("episodeIds") or ():
                        if type(eid) is int:
                            sonarr_episode_ids.add(eid)
                    if type(data.get("fileId")) is int:
                        file_ids.add(("sonarr", data["fileId"]))
                hashes.update(data.get("hashes") or ())
                for key in ("pin", "nativePin"):
                    if isinstance(data.get(key), str):
                        paths.add(os.path.normpath(data[key]))
    return {
        "hashes": hashes,
        "radarr_movie_ids": radarr_movie_ids,
        "sonarr_series_ids": sonarr_series_ids,
        "sonarr_episode_ids": sonarr_episode_ids,
        "file_ids": file_ids,
        "paths": paths,
    }


def _scan_queue(config):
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
    pending_jobs = []
    running_jobs = []
    for file in sorted((queue / "jobs").glob("*.json")):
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
        job_state = job.get("state")
        if job_state == "BLOCKED":
            review_job(job, raw, file, queue, pim, reviewed, protected)
        elif job_state == "PENDING":
            pending_jobs.append(job)
        elif job_state == "RUNNING":
            running_jobs.append(job)
        else:
            engine.check(job_state == "DONE", "PIM_QUEUE_NOT_DRAINED")
        events = job.get("events")
        engine.check(
            type(events) is list and all(type(e) is str for e in events),
            "PIM_JOB_EVENTS_INVALID",
        )
        owned.update(events)

    unowned_events = sorted(
        (file for file in (queue / "events").glob("*.import") if file.name not in owned),
        key=lambda p: p.name,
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
    return {
        "queue": queue,
        "pending_jobs": pending_jobs,
        "running_jobs": running_jobs,
        "unowned_events": unowned_events,
    }


def check_queue(config):
    state = _scan_queue(config)
    engine.check(
        not state["running_jobs"] and not state["pending_jobs"],
        "PIM_QUEUE_NOT_DRAINED",
    )
    engine.check(not state["unowned_events"], "PIM_IMPORT_PENDING")


def check_queue_for_resume(config, journal, *, pending_disk_work, path_expander=None):
    state = _scan_queue(config)
    engine.check(not state["running_jobs"], "PIM_QUEUE_NOT_DRAINED")
    if not pending_disk_work:
        return
    queue = state["queue"]
    event_paths = list(state["unowned_events"])
    for job in state["pending_jobs"]:
        events = job["events"]
        engine.check(bool(events), "PIM_QUEUE_NOT_DRAINED")
        for name in events:
            event_paths.append(queue / "events" / name)
    if not event_paths:
        return
    scope = _journal_scope(journal)
    for event_file in event_paths:
        raw = checked_file(event_file, "PIM_IMPORT_PENDING")
        parsed = _parse_import_event(raw, event_file.name)
        engine.check(parsed["download_id"] not in scope["hashes"], "PIM_IMPORT_PENDING")
        if parsed["app"] == "radarr":
            engine.check(
                parsed["movie_id"] not in scope["radarr_movie_ids"],
                "PIM_IMPORT_PENDING",
            )
            if parsed["file_id"] is not None:
                engine.check(
                    ("radarr", parsed["file_id"]) not in scope["file_ids"],
                    "PIM_IMPORT_PENDING",
                )
        else:
            engine.check(
                parsed["series_id"] not in scope["sonarr_series_ids"],
                "PIM_IMPORT_PENDING",
            )
            engine.check(
                not (parsed["episode_ids"] & scope["sonarr_episode_ids"]),
                "PIM_IMPORT_PENDING",
            )
            engine.check(
                ("sonarr", parsed["file_id"]) not in scope["file_ids"],
                "PIM_IMPORT_PENDING",
            )
        for kind, raw_path in (("source", parsed["sourcepath"]), ("media", parsed["media_path"])):
            if path_expander is not None:
                candidates = path_expander(parsed["app"], raw_path, kind)
            else:
                candidates = {os.path.normpath(raw_path)}
            engine.check(
                bool(candidates)
                and not any(
                    engine.inside(c, jp) or engine.inside(jp, c)
                    for c in candidates
                    for jp in scope["paths"]
                ),
                "PIM_IMPORT_PENDING",
            )
