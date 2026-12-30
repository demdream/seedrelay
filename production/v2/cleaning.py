"""Cleaner under the common lock: qBit deregistration and revalidated disk/pin cleanup.

Normal apply runs without ExternalExclusionContract (external_exclusion=False),
reusing engine.filesystem_stage(..., revalidate=verify, external_exclusion=False),
media_proof, guard ownership/hash checks, inode identity, hardlink count, and
symlink ownership checks. Residual TOCTOU races (stat/unlink, simultaneous media
disappearance, inode replacement, late cross-seed) are explicitly accepted under
these business controls; no zero-risk claim is made.
"""

import math
import os
import re
import time

from backend import engine
from blocked_review import check_queue, check_queue_for_resume
from configuration import Block as ConfigBlock
from configuration import absolute


class ExternalExclusionContract:
    """Runtime verifier proving external qBit/Arr/cross-seed writers are excluded.

    Production V2 does not implement this contract (no Docker maintenance window
    or shared filesystem lease). Only an explicit runtime verifier — never a
    configuration boolean or administrative assertion — may authorize destructive
    execution (for example, in isolated synthetic test harnesses).
    """

    def assert_exclusive(self, stage):
        raise NotImplementedError


def _verify_exclusion(exclusion, stage):
    engine.check(
        isinstance(exclusion, ExternalExclusionContract),
        "DESTRUCTIVE_CLEANER_NO_RUNTIME_EXCLUSION",
    )
    engine.check(exclusion.assert_exclusive(stage) is True, "EXTERNAL_EXCLUSION_UNVERIFIED")


# Counters and upload states are deliberately excluded. File identity, paths,
# categories/exclusions, completeness and every file remain in the observation.
def torrent_key(t):
    engine.check(isinstance(t, dict), "TORRENT_METADATA_INVALID")
    h = t.get("hash")
    engine.check(
        isinstance(h, str) and re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", h) is not None,
        "TORRENT_IDENTITY",
    )
    engine.check(
        type(t.get("save_path")) is str
        and bool(t["save_path"])
        and type(t.get("state")) is str
        and bool(t["state"])
        and type(t.get("category")) is str
        and type(t.get("tags")) is str
        and type(t.get("progress")) in (int, float)
        and math.isfinite(t["progress"]),
        "TORRENT_METADATA_INVALID",
    )
    if t.get("content_path") is not None:
        engine.check(type(t["content_path"]) is str, "TORRENT_METADATA_INVALID")
    for k in ("size", "total_size"):
        if t.get(k) is not None:
            engine.check(type(t[k]) is int and t[k] >= 0, "TORRENT_METADATA_INVALID")
    files = t.get("files")
    engine.check(type(files) is list and bool(files), "TORRENT_FILES")
    for f in files:
        engine.check(
            isinstance(f, dict)
            and type(f.get("name")) is str
            and bool(f["name"])
            and type(f.get("size")) is int
            and f["size"] >= 0,
            "TORRENT_FILES",
        )
        if f.get("index") is not None:
            engine.check(type(f["index"]) is int and f["index"] >= 0, "TORRENT_METADATA_INVALID")
        if f.get("priority") is not None:
            engine.check(type(f["priority"]) is int, "TORRENT_METADATA_INVALID")
        if f.get("progress") is not None:
            engine.check(
                type(f["progress"]) in (int, float) and math.isfinite(f["progress"]),
                "TORRENT_METADATA_INVALID",
            )
    return {
        key: t.get(key)
        for key in (
            "hash",
            "save_path",
            "content_path",
            "category",
            "tags",
            "progress",
            "size",
            "total_size",
        )
    } | {
        "files": sorted(
            [
                {k: f.get(k) for k in ("index", "name", "size", "progress", "priority")}
                for f in files
            ],
            key=lambda f: (f["name"], f.get("index") or 0),
        )
    }


def _strict_subpath(path, root):
    return engine.inside(path, root) and path.rstrip("/") != root.rstrip("/")


def _expand_import_paths(t, app, raw_path, kind="source"):
    try:
        safe_raw = absolute(raw_path)
    except ConfigBlock:
        return set()
    candidates = set()
    if kind == "media":
        maps = t.maps(app)
        if any(_strict_subpath(safe_raw, src) for src, _ in maps):
            try:
                candidates.add(t.translate(safe_raw, maps))
            except engine.Block:
                return set()
        else:
            media_roots = [*t.pc.get("mediaRoots", ()), *t.config.get("native_roots", ())]
            if any(_strict_subpath(safe_raw, root) for root in media_roots):
                candidates.add(safe_raw)
    else:
        for maps in (t.maps("qbittorrent"), t.maps(app)):
            if any(_strict_subpath(safe_raw, src) for src, _ in maps):
                try:
                    candidates.add(t.translate(safe_raw, maps))
                except engine.Block:
                    return set()
        if not candidates and _strict_subpath(safe_raw, "/downloads"):
            downloads_root = t.pc.get("downloadsRoot", "")
            if downloads_root:
                candidates.add(downloads_root.rstrip("/") + safe_raw[len("/downloads") :])
        if not candidates:
            known_roots = [t.pc.get("downloadsRoot", ""), *t.config.get("native_roots", ())]
            if any(root and _strict_subpath(safe_raw, root) for root in known_roots):
                candidates.add(safe_raw)
    if not candidates:
        return set()
    expanded = set(candidates)
    topology = list(t.topology())
    for item in candidates:
        matches = [(logical, roots) for logical, roots in topology if engine.inside(item, logical)]
        if matches:
            longest = max(len(logical) for logical, _ in matches)
            for logical, roots in matches:
                if len(logical) == longest:
                    suffix = item[len(logical) :]
                    for root in roots:
                        expanded.add(os.path.normpath(root + suffix))
    return expanded


def _pending_disk_work(j):
    if j.get("unlink_intent") is not None:
        return True
    unlinked = set(j.get("unlinked") or ())
    for group in j.get("groups") or ():
        for node in group.get("nodes") or ():
            for path, _ in engine.unlink_entries(node):
                if path not in unlinked:
                    return True
            for guard in node.get("guards") or ():
                try:
                    data = engine.read(guard["path"])
                except (OSError, ValueError, TypeError, engine.Block):
                    return True
                if data.get("retiredBy") != j["id"] or data.get("status") != "retired":
                    return True
    return False


def _verify_scoped_arr(j, snap):
    for group in j["groups"]:
        for node in group["nodes"]:
            for media in node["media"]:
                app = media["app"]
                entity = media["entity"]
                expected_rows = [r for r in j["db"].get(app, []) if r["entity"] == entity]
                actual_rows = [r for r in snap["db"].get(app, []) if r["entity"] == entity]
                engine.check(actual_rows == expected_rows and bool(actual_rows), "ARR_CHANGED")
            if node["proof"] == "superseded":
                for guard in node["guards"]:
                    gd = guard["data"]
                    app = gd["app"]
                    ids = gd["episodeIds"] if app == "sonarr" else [gd["entityId"]]
                    replacements = [r for r in snap["db"].get(app, []) if r["entity"] in ids]
                    engine.check(
                        bool(ids)
                        and len(replacements) == len(ids)
                        and all(r["file"] != gd["fileId"] for r in replacements),
                        "ARR_CHANGED",
                    )


class Revalidator:
    def __init__(self, backend, exclusion=None, *, resume_scope=False, pending_disk_work=True):
        self.t = backend
        self.exclusion = exclusion
        self.resume_scope = resume_scope
        self.pending_disk_work = pending_disk_work

    def __call__(self, j):
        if self.exclusion is not None:
            _verify_exclusion(self.exclusion, "revalidate")
        t = self.t
        if self.resume_scope:
            check_queue_for_resume(
                t.config,
                j,
                pending_disk_work=self.pending_disk_work,
                path_expander=lambda app, raw_path, kind="source": _expand_import_paths(
                    t, app, raw_path, kind
                ),
            )
        else:
            check_queue(t.config)
        engine.check(engine.digest(t.config) == j["config"], "CONFIG_CHANGED")
        snap = t.scan()
        expected_guards = {
            g["path"]: g for group in j["groups"] for n in group["nodes"] for g in n["guards"]
        }
        for error in snap["errors"]:
            guard = expected_guards.get(error.get("path"))
            authorized = set(j["unlinked"])
            if j.get("unlink_intent") and not os.path.lexists(j["unlink_intent"]):
                authorized.add(j["unlink_intent"])
            expected_removal = (
                guard
                and error["reason"] == "GUARD_UNRESOLVED"
                and guard["data"].get("nativePin") in authorized
            )
            engine.check(
                expected_removal and engine.digest(engine.read(guard["path"])) == guard["hash"],
                "REFERENCE_GRAPH_INCOMPLETE",
            )
        if self.resume_scope:
            _verify_scoped_arr(j, snap)
        else:
            engine.check(snap["db"] == j["db"], "ARR_CHANGED")
        expected = {x["hash"]: x for x in j["torrent_keys"] if x["hash"] not in j["removed"]}
        actual = {x["hash"]: torrent_key(x) for x in snap["torrents"]}
        # Lost DELETE response can only reconcile to absence; never retry POST.
        intent = j.get("delete_intent")
        if intent and intent not in actual:
            expected.pop(intent, None)
        if self.resume_scope:
            engine.check(not (set(j["removed"]) & set(actual)), "QBIT_STRUCTURE_CHANGED")
            engine.check(
                all(actual.get(h) == item for h, item in expected.items()),
                "QBIT_STRUCTURE_CHANGED",
            )
        else:
            engine.check(actual == expected, "QBIT_STRUCTURE_CHANGED")
        gone = set(j["unlinked"])
        if j.get("unlink_intent") and not os.path.lexists(j["unlink_intent"]):
            gone.add(j["unlink_intent"])
        for g in j["groups"]:
            engine.media_proof(g)
            for original in g["nodes"]:
                surviving = [a for a in original["aliases"] if a["path"] not in gone]
                node = snap["nodes"].get(original["key"])
                if not surviving:
                    engine.check(node is None, "DELETED_INODE_REFERENCED")
                    continue
                proof_ok = node is not None and (
                    node["proof"] == original["proof"]
                    or (
                        original["proof"] == "superseded"
                        and node["proof"] == "unknown"
                        and any(
                            guard["data"].get("nativePin") in gone for guard in original["guards"]
                        )
                    )
                )
                engine.check(
                    node is not None
                    and node["signature"] == original["signature"]
                    and node["aliases"] == surviving
                    and node["nlink"] == len(surviving)
                    and node["media"] == original["media"]
                    and proof_ok,
                    "FILESYSTEM_CHANGED",
                )

                # cleanup_proven depends on qBit registration and disappears after
                # DELETE. Preserve original authority; verify raw target + lstat.
                def project(links):
                    return sorted(
                        [{k: x[k] for k in ("path", "raw", "signature")} for x in links],
                        key=lambda x: x["path"],
                    )

                engine.check(
                    project(node["links"])
                    == project([x for x in original["links"] if x["path"] not in gone]),
                    "SYMLINK_REFERENCES_CHANGED",
                )
                expected_hashes = set(original["hashes"]) - set(j["removed"])
                if intent not in actual:
                    expected_hashes.discard(intent)
                engine.check(set(node["hashes"]) == expected_hashes, "NEW_TORRENT_REFERENCE")
                for guard in original["guards"]:
                    value = engine.read(guard["path"])
                    engine.check(
                        engine.digest(value) == guard["hash"]
                        or (value.get("retiredBy") == j["id"] and value.get("status") == "retired"),
                        "GUARD_CHANGED",
                    )
                for torrent in snap["torrents"]:
                    if torrent["hash"] in g["hashes"]:
                        engine.check(
                            torrent.get("state")
                            in (
                                "stalledUP",
                                "uploading",
                                "stoppedUP",
                                "pausedUP",
                                "queuedUP",
                                "forcedUP",
                            ),
                            "TORRENT_NOT_STABLE",
                        )
                        engine.check(
                            engine.threshold(torrent, t.c, original["proof"]), "RETENTION_CHANGED"
                        )


def run_disk_cleanup(t, j, jp, verify, *, exclusion=None, finalize=True):
    """Disk unlink/guard retirement requires a verified runtime exclusion fence."""
    _verify_exclusion(exclusion, "pre_filesystem")
    engine.filesystem_stage(
        t, j, jp, revalidate=verify, external_exclusion=False, finalize=finalize
    )


def _reconcile_delete_intent_for_resume(t, j, jp):
    intent = j.get("delete_intent")
    if not intent:
        return
    present = any(x["hash"] == intent for x in engine.torrent_info(t))
    engine.check(not present, "DELETE_OUTCOME_REQUIRES_REVIEW")
    if intent not in j["removed"]:
        j["removed"].append(intent)
    j["delete_intent"] = None
    group_hashes = {h for g in j["groups"] for h in g["hashes"]}
    if group_hashes.issubset(set(j["removed"])):
        j["phase"] = "torrents_removed"
    engine.durable(jp, j)


def _can_rollback_prepared(j):
    return (
        j.get("phase") == "prepared"
        and not j.get("removed")
        and not j.get("delete_intent")
        and not j.get("unlinked")
        and not j.get("unlink_intent")
    )


def _rollback_prepared(t, j, jp, reason, start):
    live = {x["hash"]: x for x in engine.torrent_info(t)}
    for h, orig_state in (j.get("original_states") or {}).items():
        if orig_state not in ("stoppedUP", "pausedUP") and h in live:
            if live[h].get("state") in ("stoppedUP", "pausedUP"):
                t.mutation("torrents/start", h)
    rolled_back = dict(j, phase="rolled-back", rollback_reason=reason)
    archive = t.state / "transactions" / (j["id"] + ".json")
    engine.durable(archive, rolled_back)
    j["phase"] = "done"
    j["outcome"] = "rolled-back"
    j["rollback_reason"] = reason
    engine.durable(jp, j)
    return {
        "mode": "rolled_back",
        "qbit_deregistration": "rolled_back",
        "disk_cleanup": "none",
        "groups": 1,
        "removed_torrents": 0,
        "removed_names": [],
        "removed_entries": 0,
        "requests": t.requests,
        "seconds": time.monotonic() - start,
    }


def run(t, apply=False, *, exclusion=None):
    start = time.monotonic()
    t.deadline = start + t.c["scan_seconds"] * 10
    t.state.mkdir(parents=True, exist_ok=True)
    jp = t.state / "transaction.json"
    pending = engine.read(jp) if jp.exists() else None
    if apply == "resume":
        engine.check(
            pending and pending.get("phase") in ("prepared", "torrents_removed"),
            "NO_RESUMABLE_TRANSACTION",
        )
        if exclusion is not None:
            _verify_exclusion(exclusion, "resume")
    if pending and pending.get("phase") != "done":
        # Automatic replay after an uncertain mutation is forbidden. Explicit
        # --resume reconciles the recorded intent under the same lock.
        engine.check(apply == "resume", "RECOVERY_REQUIRES_EXPLICIT_RESUME")
        j = pending
    else:
        if apply and t.c["enabled"] and not t.c["dry_run"] and exclusion is not None:
            _verify_exclusion(exclusion, "pre_scan")
        snap = t.scan()
        groups = engine.plans(snap, t.c)
        eligible = [g for g in groups if not g["reasons"]][: t.c["max_groups_per_run"]]
        report = {
            "mode": "audit",
            "groups": groups,
            "entries": snap["entries"],
            "errors": snap["errors"],
            "selected": len(eligible),
            "requests": t.requests,
            "seconds": time.monotonic() - start,
        }
        if not apply or not t.c["enabled"] or t.c["dry_run"] or not eligible:
            return report
        if exclusion is not None:
            _verify_exclusion(exclusion, "pre_transaction")
        check_queue(t.config)
        # One group per journal. The scheduler can repeat up to the configured
        # limit (null: until no eligible group), with fresh proofs for each group.
        j = {
            "id": "seedrelay-v2-" + str(time.time_ns()),
            "phase": "prepared",
            "groups": eligible[:1],
            "removed": [],
            "unlinked": [],
            "delete_intent": None,
            "unlink_intent": None,
            "db": snap["db"],
            "config": engine.digest(t.config),
            "torrent_keys": [torrent_key(x) for x in snap["torrents"]],
            "torrent_names": {
                x["hash"]: x.get("name", "")
                for x in snap["torrents"]
                if x["hash"] in eligible[0]["hashes"]
            },
        }
        verify = Revalidator(t, exclusion=exclusion)
        verify(j)
        engine.preflight_guards(j)
        engine.durable(jp, j)
    engine.check(t.c["enabled"] and not t.c["dry_run"], "DESTRUCTIVE_GATE_CLOSED")
    if exclusion is not None:
        _verify_exclusion(exclusion, "pre_api")
    if apply == "resume" and j["phase"] == "prepared":
        if j.get("delete_intent"):
            _reconcile_delete_intent_for_resume(t, j, jp)
        if j["phase"] == "prepared":
            verify = Revalidator(t, exclusion=exclusion)
            try:
                verify(j)
            except engine.Block as error:
                if _can_rollback_prepared(j) and str(error) in (
                    "PIM_IMPORT_PENDING",
                    "PIM_QUEUE_NOT_DRAINED",
                    "ARR_CHANGED",
                    "QBIT_STRUCTURE_CHANGED",
                ):
                    return _rollback_prepared(t, j, jp, str(error), start)
                raise
    if apply == "resume" and j["phase"] == "torrents_removed":
        engine.check(not j.get("delete_intent"), "UNRESOLVED_DELETE_INTENT")
        group_hashes = {h for g in j["groups"] for h in g["hashes"]}
        engine.check(group_hashes.issubset(set(j["removed"])), "UNRESOLVED_DELETE_INTENT")
        pending_work = _pending_disk_work(j)
        verify = Revalidator(
            t,
            exclusion=exclusion,
            resume_scope=True,
            pending_disk_work=pending_work,
        )
    else:
        verify = Revalidator(t, exclusion=exclusion)
    verify(j)
    if j["phase"] == "prepared":
        engine.api_stage(t, j, jp, revalidate=verify)
    engine.remaining_references(t, j)
    if exclusion is not None:
        run_disk_cleanup(t, j, jp, verify, exclusion=exclusion, finalize=False)
    else:
        engine.filesystem_stage(
            t, j, jp, revalidate=verify, external_exclusion=False, finalize=False
        )
    verify(j)
    done = dict(j, phase="done")
    archive = t.state / "transactions" / (j["id"] + ".json")
    engine.durable(archive, done)
    j["phase"] = "done"
    engine.durable(jp, j)
    return {
        "mode": "completed",
        "qbit_deregistration": "completed",
        "disk_cleanup": "completed",
        "groups": 1,
        "removed_torrents": len(j["removed"]),
        "removed_names": [j.get("torrent_names", {}).get(h, "") for h in j["removed"]],
        "removed_entries": len(j["unlinked"]),
        "requests": t.requests,
        "seconds": time.monotonic() - start,
    }
