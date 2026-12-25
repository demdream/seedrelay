"""Optional Unraid notification spool. No bot credentials or host executable in Docker."""

import hashlib
import os
import re
import time
from pathlib import Path

import retention
from backend import engine


def enabled(c):
    return c["notifications"]["enabled"]


def free_space(c):
    values = {}
    for root in c["native_roots"]:
        try:
            s = os.statvfs(root)
            values[root] = s.f_bavail * s.f_frsize
        except OSError:
            pass
    return values


def summary():
    return {
        "groups_scanned": 0,
        "removed_torrents": 0,
        "removed_entries": 0,
        "deleted_names": [],
        "errors": [],
        "dry_run": False,
        "eligible_in_audit": 0,
    }


def observe(summary_data, result):
    summary_data["groups_scanned"] += (
        len(result.get("groups", []))
        if isinstance(result.get("groups"), list)
        else result.get("groups", 0)
    )
    summary_data["removed_torrents"] += result.get("removed_torrents", 0)
    summary_data["removed_entries"] += result.get("removed_entries", 0)
    if result.get("mode") == "audit":
        summary_data["eligible_in_audit"] += result.get("selected", 0)
    summary_data["deleted_names"].extend(result.get("removed_names", []))
    summary_data["errors"].extend(
        str(item.get("reason", "UNKNOWN"))[:80] for item in result.get("errors", [])
    )


def _safe(value, limit):
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(value))[:limit]


def _details(data, status, code=None):
    lines = [
        "Statut : " + status,
        "Groupes analysés : " + str(data["groups_scanned"]),
        "Torrents supprimés : " + str(data["removed_torrents"]),
        "Entrées nettoyées : " + str(data["removed_entries"]),
        "Anomalies : " + str(len(data["errors"])),
    ]
    if data.get("dry_run"):
        lines.append("SIMULATION : aucun torrent réellement supprimé.")
        lines.append("Groupes éligibles en audit : " + str(data["eligible_in_audit"]))
    if code:
        lines.append("Cause : " + _safe(code, 100))
    names = data["deleted_names"]
    if names:
        lines.append("Torrents :")
        lines.extend("- " + _safe(name, 110) for name in names[:6])
        if len(names) > 6:
            lines.append("... et " + str(len(names) - 6) + " autres")
    if data["errors"]:
        reasons = {}
        for r in data["errors"]:
            reasons[r] = reasons.get(r, 0) + 1
        lines.append(
            "Anomalies : "
            + ", ".join(_safe(k, 60) + " x" + str(v) for k, v in sorted(reasons.items()))[:450]
        )
    deltas = data.get("pool_free_delta_observed", {})
    if deltas:
        rendered = [
            Path(p).name + " " + ("+" if n >= 0 else "") + f"{n / (1024**3):.2f} Gio"
            for p, n in sorted(deltas.items())
            if abs(n) >= 1024**2
        ]
        if rendered:
            lines.append("Espace libre observé : " + ", ".join(rendered[:6]))
            lines.append("Variation pouvant inclure des écritures concurrentes.")
    return "\n".join(lines)[:3000]


def enqueue(c, kind, day=None, data=None, code=None, context=None):
    if not enabled(c):
        return False
    assert kind in ("cleaner", "critical")
    if kind == "cleaner":
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", day)
        name = "cleaner-" + day + ".json"
        severity = "warning" if code or (data and data["errors"]) else "normal"
        status = (
            "report différé (revue requise)"
            if code
            else "simulation (aucune suppression)"
            if data and data.get("dry_run")
            else "terminé"
            if data and data["removed_torrents"]
            else "aucune suppression"
        )
        subject = "SeedRelay - bilan Cleaner " + day
        description = (
            ("Alerte : " + code)
            if code
            else (str(data["removed_torrents"]) + " torrent(s) supprimé(s)")
        )
        message = _details(data or summary(), status, code)
    else:
        ctx = context if isinstance(context, dict) else {}
        tx_id = _safe(ctx.get("transaction", ""), 80) if ctx.get("transaction") else ""
        group = _safe(ctx.get("group", ""), 80) if ctx.get("group") else ""
        blocked_action = (
            _safe(ctx.get("blocked_action", ""), 120) if ctx.get("blocked_action") else ""
        )
        dedup_raw = "|".join((_safe(code, 100), tx_id, blocked_action))
        digest = hashlib.sha256(dedup_raw.encode("utf-8")).hexdigest()[:16]
        name = "critical-" + digest + ".json"
        severity = "alert"
        subject = "SeedRelay - arrêt de sécurité"
        description = "Intervention et revue nécessaires : " + _safe(code, 100)
        lines = ["SeedRelay est désarmé. Cause : " + _safe(code, 100)]
        if tx_id:
            lines.append("Transaction : " + tx_id)
        if group:
            lines.append("Groupe : " + group)
        if blocked_action:
            lines.append("Action bloquée : " + blocked_action)
        lines.append(
            "Revue manuelle requise : inspecter les journaux "
            "et les transactions avant toute reprise."
        )
        message = "\n".join(lines)[:3000]
    directory = Path(c["state"]) / "notifications" / "pending"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    filename = directory / name
    if any(
        (directory.parent / folder / name).exists()
        or (directory.parent / folder / name).is_symlink()
        for folder in ("pending", "processing", "sent", "failed")
    ):
        return False  # No automatic resend, even after relay acknowledgement.
    receipts_path = directory.parent / "receipts.json"
    try:
        os.lstat(receipts_path)
    except FileNotFoundError:
        pass
    else:
        try:
            notif_fd = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return False
        try:
            receipts = retention.read_json_at(notif_fd, "receipts.json")
        except Exception:
            return False
        finally:
            os.close(notif_fd)
        if not retention.validate_receipts(receipts):
            return False
        if kind == "cleaner":
            purged_before = receipts.get("cleaner_purged_before")
            if (purged_before and day <= purged_before) or day in receipts.get("cleaner_dates", []):
                return False
        elif name in receipts.get("critical_names", []):
            return False
    payload = {
        "schema": 1,
        "severity": severity,
        "subject": subject,
        "description": _safe(description, 180),
        "message": message,
        "created_at": time.time(),
    }
    engine.durable(filename, payload)
    return True
