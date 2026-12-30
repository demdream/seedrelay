#!/usr/bin/env python3
"""One owner, one shared lock, sequential PIM jobs and daily Cleaner."""

import argparse
import contextlib
import copy
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from backend import Backend, engine
from cleaning import run
from configuration import Block, load, require
from logging_v2 import log_event, set_force_stderr
from notifications import enabled as notifications_enabled
from notifications import enqueue, free_space, observe, summary
from retention import (
    durable_json_at,
    ensure_baseline,
    ensure_safe_subpath,
    probe_atomic_noreplace_support,
    run_retention,
)

HERE = Path(__file__).resolve().parent
STOP = False
ACTIVE_CONFIG = None
DISARM_ON_ERROR = False


def stopping(*_):
    global STOP
    STOP = True


def due(now, schedule, last_day):
    # Wall clock calendar date, not a 24-hour timer: repeated DST hour runs once;
    # skipped hour runs at the first subsequent observation on that local day.
    return now.strftime("%Y-%m-%d") != last_day and now.strftime("%H:%M") >= schedule


def cleaner_due(c, now, last_day):
    # A disabled Cleaner never starts a scan or sends a nightly digest.
    # PIM processing and its critical alerts remain independent.
    return c["cleaner"]["enabled"] and due(now, c["cleaner"]["schedule"], last_day)


def next_cleaner_run(c, now=None):
    if not c["cleaner"]["enabled"]:
        return None
    tz = ZoneInfo(c["timezone"])
    current = datetime.now(tz) if now is None else now
    hour, minute = map(int, c["cleaner"]["schedule"].split(":"))
    candidate = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if current.strftime("%H:%M") >= c["cleaner"]["schedule"]:
        candidate = (candidate + timedelta(days=1)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
    return candidate.isoformat()


def _aggregate_errors(errors):
    counts = {}
    for item in errors or ():
        reason = error_code(item) if not isinstance(item, str) else item
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,60}(?::[A-Z0-9_]{1,40})?", reason):
            reason = "ERROR"
        counts[reason] = counts.get(reason, 0) + 1
    return counts


def persist_cleaner_day(c, daily, baseline, day, code=None):
    if daily is None:
        return
    after = free_space(c)
    daily["pool_free_delta_observed"] = {
        path: after[path] - amount for path, amount in baseline.items() if path in after
    }
    report_record = {
        "schema": 1,
        "day": day,
        "dry_run": bool(daily.get("dry_run")),
        "status": "deferred" if code else "completed",
        "code": code,
        "groups_scanned": daily.get("groups_scanned", 0),
        "eligible_in_audit": daily.get("eligible_in_audit", 0),
        "removed_torrents": daily.get("removed_torrents", 0),
        "removed_entries": daily.get("removed_entries", 0),
        "error_count": len(daily.get("errors", [])),
        "errors": _aggregate_errors(daily.get("errors", [])),
        "recorded_at": time.time(),
    }
    reports_fd = ensure_safe_subpath(Path(c["state"]), ("cleaner", "reports"))
    try:
        durable_json_at(reports_fd, f"cleaner-{day}.json", report_record)
    finally:
        os.close(reports_fd)


def notify_cleaner_day(c, daily, baseline, day, code=None):
    # Capture per-run values explicitly: no closures over a scheduler loop.
    if daily is None:
        return
    persist_cleaner_day(c, daily, baseline, day, code=code)
    if not notifications_enabled(c):
        return
    try:
        spooled = enqueue(c, "cleaner", day=day, data=daily, code=code)
        if spooled:
            log_event("notifications", "notification_spooled", config=c, kind="cleaner", day=day)
        else:
            log_event(
                "notifications",
                "notification_spool_skipped",
                level="DEBUG",
                config=c,
                kind="cleaner",
                day=day,
                reason="DEDUPLICATED",
            )
    except Exception:
        log_event(
            "notifications",
            "notification_spool_failed",
            level="ERROR",
            config=c,
            kind="cleaner",
            status="SEEDRELAY_NOTIFICATION_SPOOL_FAILED",
        )


@contextlib.contextmanager
def lock(state):
    p = Path(state) / "operation.lock"
    fd = os.open(p, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def prepare(c):
    state = Path(c["state"])
    state.mkdir(parents=True, exist_ok=True)
    require(str(state.resolve()) == str(state), "STATE_ALIAS")
    if notifications_enabled(c):
        (state / "notifications/pending").mkdir(parents=True, exist_ok=True)
    runtime = state / "runtime"
    runtime.mkdir(exist_ok=True)
    # The Node PIM child must consume the same resolved configuration as Python.
    # In particular, template variables and topology overlays must not diverge.
    engine.durable(runtime / "effective-config.json", c)
    pins = {
        **copy.deepcopy(c["pins"]),
        "mountContract": c["mount_contract"],
        "arrConnections": c["arr"],
        "arrMappings": sorted(
            {a: b for a, b in c["mappings"]["radarr"] + c["mappings"]["sonarr"]}.items(),
            key=lambda pair: -len(pair[0]),
        ),
        "guardRootsPim": [str(state / "pim" / app / "state/guards") for app in c["arr"]],
        "journalRootsPim": [str(state / "pim" / app / "state/pin-migrations") for app in c["arr"]],
        "referenceRootsPim": [c["pins"]["downloadsRoot"], *c["pins"]["mediaRoots"]],
    }
    # Legacy names only serve the retained guard schema; no host access.
    pins["downloadsHostRoot"] = pins["downloadsRoot"]
    for store in pins["stores"]:
        store["hostRoot"] = store["root"]
        for b in store["backends"]:
            b["hostPinRoot"] = b["pinRoot"]
    engine.durable(runtime / "pins.json", pins)
    for app in c["arr"]:
        for folder in (
            "state/guards",
            "state/transactions",
            "state/transactions-v2",
            "state/pin-migrations",
            "logs",
        ):
            (state / "pim" / app / folder).mkdir(parents=True, exist_ok=True)
    for folder in ("events", "jobs", "logs"):
        (state / "queue" / folder).mkdir(parents=True, exist_ok=True)
    (state / "cleaner/reports").mkdir(parents=True, exist_ok=True)
    return runtime


def pim_journals(state):
    state = Path(state)
    running = set()
    for p in (state / "queue/jobs").glob("*.json"):
        j = engine.read(p)
        require(isinstance(j, dict), "PIM_JOB_CORRUPT")
        if j.get("state") == "RUNNING":
            txid = j.get("txId")
            require(
                isinstance(txid, str) and re.fullmatch(r"[a-f0-9]{64}", txid) is not None,
                "PIM_JOB_CORRUPT",
            )
            running.add("v34-" + txid + ".json")
    require(len(running) <= 1, "MULTIPLE_RUNNING_JOBS")
    for app in ("radarr", "sonarr"):
        for folder in ("transactions", "transactions-v2", "batches", "pin-migrations"):
            for p in (state / "pim" / app / "state" / folder).glob("*.json"):
                data = engine.read(p)
                require(isinstance(data, dict), "PIM_TRANSACTION_CORRUPT")
                phase = data.get("phase")
                require(phase != "manual-recovery-required", "PIM_MANUAL_RECOVERY")
                require(not data.get("rollbackErrors"), "PIM_ROLLBACK_ERRORS")
                require(
                    phase in ("done", "committed", "rolled-back") or p.name in running,
                    "UNOWNED_PIM_TRANSACTION",
                )


def tick(c, filename, fd, ingest_only=False):
    pim_journals(c["state"])
    runtime = Path(c["state"]) / "runtime"
    result = runtime / "result.json"
    result.unlink(missing_ok=True)
    env = {
        **os.environ,
        "PIM_QUEUE": str(Path(c["state"]) / "queue"),
        "SEEDRELAY_STATE": c["state"],
        "SEEDRELAY_CONFIG": str(Path(c["state"]) / "runtime/effective-config.json"),
        "PIM_PIN_CONFIG": str(runtime / "pins.json"),
        "PIM_RESULT": str(result),
        "PIM_QBIT_CONFIG": str(HERE / "qbit-config.js"),
        "SEEDRELAY_LOG_LEVEL": c["logging"]["level"],
        "SEEDRELAY_V2_SILENCE_RAW_CORE_LOG": "1",
    }
    # A child retains the lock across parent failure. Docker stop requests a
    # boundary, not an asynchronous kill in the middle of a transaction.
    proc = subprocess.Popen(
        ["node", str(HERE / "tick.js")] + (["--ingest-only"] if ingest_only else []),
        env=env,
        pass_fds=(fd,),
        start_new_session=True,
    )
    rc = proc.wait()
    require(rc == 0 and result.exists(), "PIM_FATAL_OR_INTERRUPTED")
    return engine.read(result)


def run_late_crossseed(c, fd):
    """Use the shared PIM proof engine as a bounded, sequential child."""
    state = Path(c["state"])
    runtime = state / "runtime"
    result = runtime / "late-crossseed-result.json"
    result.unlink(missing_ok=True)
    policy = os.environ.get("PIM_POST_IMPORT_CATEGORIES_FILE", "")
    require(bool(policy), "LATE_POLICY_REQUIRED")
    env = {
        **os.environ,
        "SEEDRELAY_CONFIG": str(runtime / "effective-config.json"),
        "SEEDRELAY_LATE_STATE": str(state),
        "SEEDRELAY_LATE_RESULT": str(result),
        "PIM_PIN_CONFIG": str(runtime / "pins.json"),
        "PIM_QBIT_CONFIG": str(HERE / "qbit-config.js"),
        "PIM_POST_IMPORT_CATEGORIES_FILE": policy,
        "SEEDRELAY_LOG_LEVEL": c["logging"]["level"],
    }
    # The inherited flock prevents another SeedRelay instance from racing us,
    # including if the supervisor exits before the Node child.
    proc = subprocess.Popen(
        ["node", str(HERE / "late-crossseed.js")],
        env=env,
        pass_fds=(fd,),
        start_new_session=True,
    )
    rc = proc.wait()
    require(rc == 0 and result.is_file(), "LATE_ENGINE_INTERRUPTED")
    data = engine.read(result)
    require(
        data.get("status") in ("DRY_RUN", "APPLIED")
        and type(data.get("changed")) is int
        and type(data.get("eligible")) is int,
        "LATE_RESULT_INVALID",
    )
    return data


def run_late_if_due(c, fd, *, clock=None, runner=run_late_crossseed):
    """Run only at an idle PIM boundary; never overlap Cleaner."""
    options = c["late_crossseed"]
    if not c["pim_enabled"] or not options["enabled"] or STOP:
        return None
    state = Path(c["state"]) / "late-crossseed"
    state.mkdir(parents=True, exist_ok=True)
    review_latch = state / "REVIEW_REQUIRED.json"
    if review_latch.exists() or review_latch.is_symlink():
        return None
    schedule = state / "schedule.json"
    now = time.time() if clock is None else clock
    prior = engine.read(schedule) if schedule.exists() else {}
    if now < prior.get("next_attempt_at", 0):
        return None
    # Record the attempt BEFORE invoking qBit: no retry storm after a crash.
    engine.durable(
        schedule,
        {"started_at": now, "next_attempt_at": now + options["interval_minutes"] * 60},
    )
    try:
        started = time.monotonic()
        result = runner(c, fd)
        duration_ms = int((time.monotonic() - started) * 1000)
        engine.durable(state / "last-result.json", {"at": now, "result": result})
        log_event(
            "late-crossseed",
            "late_crossseed_end",
            config=c,
            status="late-crossseed",
            mode=result["status"],
            eligible=result["eligible"],
            changed=result["changed"],
            duration_ms=duration_ms,
        )
        return result
    except Exception as error:
        # A qBit mutation could have completed despite lost HTTP response.
        # Latch only this feature pending operator review; PIM stays alive.
        reason = error_code(error)
        engine.durable(state / "REVIEW_REQUIRED.json", {"at": now, "reason": reason})
        log_event(
            "late-crossseed",
            "late_crossseed_review_required",
            level="WARN",
            config=c,
            status="late-crossseed-review-required",
            reason=reason,
        )
        return {"status": "REVIEW_REQUIRED", "reason": reason}


def idle_late_checkpoint(c, fd, tick_status):
    """Enforce the PIM-IDLE gate in one testable supervisor boundary."""
    if tick_status == "IDLE" and not STOP:
        return run_late_if_due(c, fd)
    return None


def error_code(error):
    value = str(error)
    return (
        value
        if re.fullmatch(r"[A-Z][A-Z0-9_]{1,60}(?::[A-Z0-9_]{1,40})?", value)
        else type(error).__name__
    )


def _critical_context(c):
    """Extract secret-free transaction/group/action context from an open cleaner journal."""
    journal = Path(c["state"]) / "cleaner/transaction.json"
    if not journal.exists() or journal.is_symlink():
        return {}
    try:
        tx = engine.read(journal)
    except Exception:
        return {}
    if not isinstance(tx, dict) or tx.get("phase") == "done":
        return {}
    ctx = {}
    if isinstance(tx.get("id"), str) and tx["id"]:
        ctx["transaction"] = tx["id"]
    groups = tx.get("groups")
    if isinstance(groups, list) and groups:
        first = groups[0] if isinstance(groups[0], dict) else {}
        hashes = first.get("hashes") if isinstance(first.get("hashes"), list) else []
        if hashes:
            ctx["group"] = f"{len(groups)} groupe(s) ({str(hashes[0])[:12]})"
        else:
            ctx["group"] = f"{len(groups)} groupe(s) (orphelin)"
    if tx.get("delete_intent"):
        ctx["blocked_action"] = f"torrents/delete ({str(tx['delete_intent'])[:12]})"
    elif tx.get("unlink_intent"):
        ctx["blocked_action"] = f"unlink ({Path(str(tx['unlink_intent'])).name})"
    elif tx.get("phase"):
        ctx["blocked_action"] = str(tx["phase"])
    return ctx


def disarm(c, code, context=None):
    latch = Path(c["state"]) / "DISARMED.json"
    if latch.exists() or latch.is_symlink():
        # Preserve the original root-cause disarm record without overwriting it.
        log_event(
            "service",
            "already_disarmed",
            level="WARN",
            config=c,
            status="already-disarmed",
            reason=code,
        )
        return
    ctx = context if context is not None else _critical_context(c)
    record = {"reason": code, "time": time.time()}
    if ctx.get("transaction"):
        record["transaction"] = ctx["transaction"]
    if ctx.get("blocked_action"):
        record["blocked_action"] = ctx["blocked_action"]
    engine.durable(latch, record)
    pending_alert_path = Path(c["state"]) / "CRITICAL_ALERT_PENDING.json"
    try:
        if enqueue(c, "critical", code=code, context=ctx):
            log_event("notifications", "notification_spooled", config=c, kind="critical", code=code)
    except Exception:
        engine.durable(
            pending_alert_path,
            {"code": code, "context": ctx, "created_at": record["time"]},
        )
        log_event(
            "notifications",
            "notification_spool_failed",
            level="ERROR",
            config=c,
            kind="critical",
            status="SEEDRELAY_NOTIFICATION_SPOOL_FAILED",
        )
    log_event(
        "service",
        "disarmed",
        level="ERROR",
        config=c,
        status="disarmed",
        reason=code,
    )


def retry_pending_critical(c):
    pending_path = Path(c["state"]) / "CRITICAL_ALERT_PENDING.json"
    if pending_path.is_symlink() or not pending_path.exists():
        return False
    data = engine.read(pending_path)
    if not isinstance(data, dict) or not isinstance(data.get("code"), str) or not data["code"]:
        return False
    try:
        enqueue(c, "critical", code=data["code"], context=data.get("context"))
    except Exception:
        return False
    pending_path.unlink(missing_ok=True)
    log_event(
        "notifications",
        "critical_alert_spooled",
        config=c,
        status="critical-alert-spooled",
        code=data["code"],
    )
    return True


def verify_image():
    manifest = HERE / "image-manifest.json"
    require(manifest.is_file(), "IMAGE_MANIFEST_MISSING")
    for rel, h in engine.read(manifest).items():
        p = HERE.parent / rel
        require(
            not p.is_symlink() and hashlib.sha256(p.read_bytes()).hexdigest() == h,
            "IMAGE_INTEGRITY",
        )


def run_scheduled_cleaner(c, statistics=None, *, exclusion=None):
    """Fresh proofs and one journal per group; null removes only the group cap."""
    started = time.monotonic()
    dry_run = bool(c["cleaner"].get("dry_run", True))
    log_event(
        "cleaner",
        "cleaner_run_start",
        config=c,
        dry_run=dry_run,
        schedule=c["cleaner"].get("schedule"),
    )
    completed = 0
    scanned = 0
    eligible = 0
    removed_torrents = 0
    removed_entries = 0
    errors = []
    limit = c["cleaner"]["max_groups_per_run"]
    while not STOP and (limit is None or completed < limit):
        report = run(Backend(c), True, exclusion=exclusion)
        engine.durable(Path(c["state"]) / "cleaner/latest-audit.json", report)
        groups_val = report.get("groups", [])
        scanned += len(groups_val) if isinstance(groups_val, list) else int(groups_val or 0)
        if report.get("mode") == "audit":
            eligible += int(report.get("selected", 0) or 0)
        elif report.get("mode") == "completed":
            eligible += 1
        removed_torrents += int(report.get("removed_torrents", 0) or 0)
        removed_entries += int(report.get("removed_entries", 0) or 0)
        errors.extend(
            str(item.get("reason", "UNKNOWN"))[:60]
            for item in (report.get("errors") or [])
            if isinstance(item, dict)
        )
        if statistics is not None:
            observe(statistics, report)
        if report["mode"] != "completed":
            break
        completed += 1
    duration_ms = int((time.monotonic() - started) * 1000)
    outcome = (
        "stopped"
        if STOP
        else "completed"
        if completed > 0 or (dry_run and eligible > 0)
        else "no_op"
    )
    log_event(
        "cleaner",
        "cleaner_run_end",
        config=c,
        duration_ms=duration_ms,
        scanned=scanned,
        eligible=eligible,
        removed_torrents=removed_torrents,
        removed_entries=removed_entries,
        errors=_aggregate_errors(errors),
        error_count=len(errors),
        dry_run=dry_run,
        outcome=outcome,
    )
    return completed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=["serve", "audit", "validate", "resume", "probe-fs"],
        nargs="?",
        default="serve",
    )
    parser.add_argument(
        "--config", default=os.environ.get("SEEDRELAY_CONFIG_FILE", "/config/config.json")
    )
    args = parser.parse_args()
    set_force_stderr(args.command != "serve")
    verify_image()
    global ACTIVE_CONFIG, DISARM_ON_ERROR
    c = load(args.config)
    ACTIVE_CONFIG = c
    if args.command == "validate":
        print(
            json.dumps(
                {
                    "status": "valid",
                    "assurance": "administrator-mount-contract",
                    "qbit_deregistration": "operational-deleteFiles-false",
                    "disk_cleanup": "operational-revalidated",
                    "mutations": 0,
                }
            )
        )
        return
    state = Path(c["state"])
    require(not state.is_symlink() and state.resolve() == state, "STATE_ALIAS")
    state.mkdir(parents=True, exist_ok=True)
    require(state.resolve() == state, "STATE_ALIAS")
    if args.command == "probe-fs":
        probe = probe_atomic_noreplace_support(state, parts=("queue", "logs"))
        print(json.dumps(probe))
        if not probe.get("supported"):
            sys.exit(1)
        return
    DISARM_ON_ERROR = args.command == "serve"
    with lock(state) as fd:
        prepare(c)
        disarm_latch = state / "DISARMED.json"
        if args.command == "serve" and (disarm_latch.exists() or disarm_latch.is_symlink()):
            retry_pending_critical(c)
        pending = state / "cleaner/transaction.json"
        if args.command == "serve" and (pending.exists() or pending.is_symlink()):
            require(engine.read(pending).get("phase") == "done", "CLEANER_RECOVERY_REQUIRED")
        if args.command == "audit":
            started = time.monotonic()
            log_event("cleaner", "cleaner_audit_start", config=c, dry_run=True)
            report = run(Backend(c), False)
            engine.durable(state / "cleaner/latest-audit.json", report)
            errors = [
                str(item.get("reason", "UNKNOWN"))[:60]
                for item in (report.get("errors") or [])
                if isinstance(item, dict)
            ]
            groups_val = report.get("groups", [])
            scanned = len(groups_val) if isinstance(groups_val, list) else int(groups_val or 0)
            log_event(
                "cleaner",
                "cleaner_audit_end",
                config=c,
                duration_ms=int((time.monotonic() - started) * 1000),
                scanned=scanned,
                eligible=int(report.get("selected", 0) or 0),
                removed_torrents=0,
                removed_entries=0,
                errors=_aggregate_errors(errors),
                error_count=len(errors),
                dry_run=True,
                outcome="completed" if report.get("selected", 0) else "no_op",
            )
            print(
                json.dumps(
                    {
                        "status": "audit",
                        "selected": report["selected"],
                        "groups": len(report["groups"]),
                    }
                )
            )
            return
        if args.command == "resume":
            # Explicit reconciliation never clears the disarm latch automatically.
            # Reconciles open Cleaner transactions under the shared lock while
            # preserving pending Arr import events for subsequent PIM execution.
            report = run(Backend(c), "resume")
            print(json.dumps(report))
            return
        signal.signal(signal.SIGTERM, stopping)
        signal.signal(signal.SIGINT, stopping)
        log_event(
            "service",
            "startup",
            config=c,
            version=os.environ.get("SEEDRELAY_VERSION", "2.0.0-beta.2"),
            commit=os.environ.get("SEEDRELAY_COMMIT", "unknown"),
            log_level=c["logging"]["level"],
            flags={
                "pim_enabled": c["pim_enabled"],
                "cleaner_enabled": c["cleaner"]["enabled"],
                "cleaner_dry_run": c["cleaner"]["dry_run"],
                "late_crossseed_enabled": c["late_crossseed"]["enabled"],
                "late_crossseed_dry_run": c["late_crossseed"]["dry_run"],
                "notifications_enabled": notifications_enabled(c),
            },
            timezone=c["timezone"],
            cleaner_schedule=c["cleaner"]["schedule"],
            next_cleaner_run=next_cleaner_run(c),
            config_validated=True,
            api_connectivity="unverified",
        )
        ensure_baseline(c)
        schedule_file = state / "schedule.json"
        last_alert_retry = time.monotonic()
        last_retention_run = time.monotonic()
        while not STOP:
            if disarm_latch.exists() or disarm_latch.is_symlink():
                now_mono = time.monotonic()
                if now_mono - last_alert_retry >= 15.0:
                    last_alert_retry = now_mono
                    retry_pending_critical(c)
                time.sleep(1)
                continue
            require(load(args.config) == c, "CONFIG_CHANGED_RESTART_REQUIRED")
            result = tick(c, args.config, fd, ingest_only=not c["pim_enabled"])
            if STOP:
                break
            last = engine.read(schedule_file).get("day") if schedule_file.exists() else None
            now = datetime.now(ZoneInfo(c["timezone"]))
            if cleaner_due(c, now, last):
                # Persist before start. An interrupted run is recovered explicitly,
                # not automatically repeated after restart or DST rollback.
                engine.durable(
                    schedule_file, {"day": now.strftime("%Y-%m-%d"), "started": time.time()}
                )
                daily = summary()
                daily["dry_run"] = c["cleaner"]["dry_run"]
                before = free_space(c)

                day = now.strftime("%Y-%m-%d")
                try:
                    run_scheduled_cleaner(c, daily)
                    notify_cleaner_day(c, daily, before, day, "STOP_REQUESTED" if STOP else None)
                except Exception as error:
                    journal = state / "cleaner/transaction.json"
                    if (journal.exists() or journal.is_symlink()) and engine.read(journal).get(
                        "phase"
                    ) != "done":
                        raise
                    # Defer Cleaner to tomorrow; PIM keeps draining immediately.
                    reason = error_code(error)
                    notify_cleaner_day(c, daily, before, day, reason)
                    log_event(
                        "cleaner",
                        "cleaner_deferred",
                        level="WARN",
                        config=c,
                        status="cleaner-deferred",
                        reason=reason,
                    )
            # PIM queue owns priority; reconciler starts only at an IDLE
            # boundary, after Cleaner and with the same inherited flock.
            idle_late_checkpoint(c, fd, result["status"])
            if result["status"] in ("IDLE", "INGESTED") and not STOP:
                now_mono = time.monotonic()
                if now_mono - last_retention_run >= 3600.0:
                    last_retention_run = now_mono
                    try:
                        ret_stats = run_retention(c)
                        if any(
                            ret_stats[k] > 0
                            for k in (
                                "logs_pruned",
                                "jsonl_rotated",
                                "reports_pruned",
                                "sent_pruned",
                            )
                        ):
                            log_event("retention", "retention_pruned", config=c, **ret_stats)
                        if ret_stats.get("rotation_diagnostics"):
                            log_event(
                                "retention",
                                "retention_rotation_refused",
                                level="WARN",
                                config=c,
                                diagnostics=ret_stats["rotation_diagnostics"],
                            )
                    except Exception as ret_err:
                        log_event(
                            "retention",
                            "retention_error",
                            level="WARN",
                            config=c,
                            reason=error_code(ret_err),
                        )
            if result["status"] in ("IDLE", "INGESTED"):
                time.sleep(1)
    log_event("service", "stopped_at_boundary", config=c, status="stopped-at-boundary")


if __name__ == "__main__":
    try:
        main()
    except BlockingIOError:
        print("INSTANCE_ALREADY_ACTIVE", flush=True)
        raise SystemExit(1) from None
    except Exception as error:
        # Never expose exception strings that can contain API URLs, keys or paths.
        try:
            if ACTIVE_CONFIG is not None and DISARM_ON_ERROR:
                disarm(ACTIVE_CONFIG, error_code(error))
        except Exception:
            pass
        ec = error_code(error)
        code = (
            ec
            if isinstance(error, (Block, engine.Block)) and ec != type(error).__name__
            else "SEEDRELAY_STOPPED_REVIEW_REQUIRED"
        )
        print(code, flush=True)
        raise SystemExit(1) from None
