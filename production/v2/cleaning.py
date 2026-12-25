"""Cleaner under the common lock: qBit deregistration and revalidated disk/pin cleanup.

Normal apply runs without ExternalExclusionContract (external_exclusion=False),
reusing engine.filesystem_stage(..., revalidate=verify, external_exclusion=False),
media_proof, guard ownership/hash checks, inode identity, hardlink count, and
symlink ownership checks. Residual TOCTOU races (stat/unlink, simultaneous media
disappearance, inode replacement, late cross-seed) are explicitly accepted under
these business controls; no zero-risk claim is made.
"""

import os
import time

from backend import engine
from blocked_review import check_queue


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
                for f in t["files"]
            ],
            key=lambda f: (f["name"], f.get("index") or 0),
        )
    }


class Revalidator:
    def __init__(self, backend, exclusion=None):
        self.t = backend
        self.exclusion = exclusion

    def __call__(self, j):
        if self.exclusion is not None:
            _verify_exclusion(self.exclusion, "revalidate")
        t = self.t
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
        engine.check(snap["db"] == j["db"], "ARR_CHANGED")
        expected = {x["hash"]: x for x in j["torrent_keys"] if x["hash"] not in j["removed"]}
        actual = {x["hash"]: torrent_key(x) for x in snap["torrents"]}
        # Lost DELETE response can only reconcile to absence; never retry POST.
        intent = j.get("delete_intent")
        if intent and intent not in actual:
            expected.pop(intent, None)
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
