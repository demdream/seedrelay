"""One administrator-owned JSON. No discovery of other container namespaces."""

import json
import math
import os
import re
import stat
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


class Block(RuntimeError):
    pass


def require(ok, code):
    if not ok:
        raise Block(code)


def inside(path, root):
    if not isinstance(path, str) or not isinstance(root, str):
        return False
    p = path.rstrip("/")
    r = root.rstrip("/")
    if not p.startswith("/") or not r.startswith("/") or not r:
        return False
    return p == r or p.startswith(r + "/")


def absolute(value):
    require(
        isinstance(value, str)
        and value.startswith("/")
        and value != "/"
        and all(p not in ("", ".", "..") for p in value.split("/")[1:])
        and not any(ord(c) < 32 for c in value),
        "INVALID_PATH",
    )
    return value


def pairs(value):
    require(isinstance(value, list) and value, "MAPPING_REQUIRED")
    seen = set()
    for item in value:
        require(isinstance(item, list) and len(item) == 2, "MAPPING_PAIR")
        a, b = map(absolute, item)
        require(a not in seen, "AMBIGUOUS_MAPPING")
        seen.add(a)
    return value


# Overrides are deliberately small: Docker/Unraid GUI exposes switches,
# while topology remains one explicit, validated structure on a read-only
# config mount. Variables never create Docker bind mounts automatically.
BOOLEAN_OVERRIDES = {
    "SEEDRELAY_PIM_ENABLED": ("pim_enabled",),
    "SEEDRELAY_NOTIFICATIONS_ENABLED": ("notifications", "enabled"),
    "SEEDRELAY_CLEANER_ENABLED": ("cleaner", "enabled"),
    "SEEDRELAY_CLEANER_DRY_RUN": ("cleaner", "dry_run"),
    "SEEDRELAY_LATE_CROSSSEED_ENABLED": ("late_crossseed", "enabled"),
    "SEEDRELAY_LATE_CROSSSEED_DRY_RUN": ("late_crossseed", "dry_run"),
}
TEXT_OVERRIDES = {
    "SEEDRELAY_CLEANER_SCHEDULE": ("cleaner", "schedule"),
    "SEEDRELAY_CLEANER_RATIO_OPERATOR": ("cleaner", "ratio_operator"),
    "SEEDRELAY_CLEANER_DAYS_OPERATOR": ("cleaner", "seed_days_operator"),
    "SEEDRELAY_TIMEZONE": ("timezone",),
    "SEEDRELAY_QBIT_URL": ("qbit", "base"),
    "SEEDRELAY_QBIT_USERNAME": ("qbit", "username"),
    "SEEDRELAY_RADARR_URL": ("arr", "radarr", "base"),
    "SEEDRELAY_SONARR_URL": ("arr", "sonarr", "base"),
}
NUMERIC_OVERRIDES = {
    "SEEDRELAY_CLEANER_MIN_RATIO": ("cleaner", "min_ratio"),
    "SEEDRELAY_CLEANER_MIN_SEED_DAYS": ("cleaner", "min_seed_days"),
}


def apply_overrides(config, filename, environ=None):
    env = os.environ if environ is None else environ
    filename = Path(filename)
    topo_path = env.get("SEEDRELAY_TOPOLOGY_FILE", "").strip()
    if topo_path:
        # Only configuration from the same admin-owned /config bind is allowed.
        absolute(topo_path)
        topology = Path(topo_path)
        require(
            topology.is_relative_to(filename.parent)
            and topology.is_file()
            and not topology.is_symlink()
            and topology.stat().st_size < 65536,
            "TOPOLOGY_FILE",
        )
        data = json.loads(topology.read_text())
        require(
            isinstance(data, dict) and set(data) == {"native_roots", "pins", "mappings"},
            "TOPOLOGY_FIELDS",
        )
        for key in ("native_roots", "pins", "mappings"):
            config[key] = data[key]
    # Old V2 configurations remain safe and usable: feature opt-in only.
    config.setdefault(
        "late_crossseed",
        {
            "enabled": False,
            "dry_run": True,
            "interval_minutes": 30,
            "max_changes_per_run": 1,
            "min_age_seconds": 3600,
        },
    )
    config.setdefault("logging", {"level": "INFO"})
    config.setdefault(
        "retention",
        {
            "logs_days": 30,
            "cleaner_reports_days": 90,
            "sent_notifications_days": 90,
            "jsonl_max_bytes": 10 * 1024 * 1024,
            "jsonl_max_files": 5,
        },
    )
    roots = env.get("SEEDRELAY_NATIVE_ROOTS", "")
    if roots:
        values = [part.strip() for part in roots.split(",")]
        require(all(values) and len(values) == len(set(values)), "NATIVE_ROOT_OVERRIDE")
        for value in values:
            absolute(value)
        config["native_roots"] = values
    for name, keys in BOOLEAN_OVERRIDES.items():
        raw = env.get(name, "")
        if raw == "":
            continue
        require(raw in ("true", "false"), "OVERRIDE_BOOLEAN:" + name)
        target = config
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = raw == "true"
    for name, keys in TEXT_OVERRIDES.items():
        raw = env.get(name, "")
        if raw == "":
            continue
        target = config
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = raw
    group_limit = env.get("SEEDRELAY_CLEANER_MAX_GROUPS_PER_RUN", "")
    if group_limit != "":
        require(
            group_limit == "unlimited"
            or (re.fullmatch(r"[1-9][0-9]*", group_limit) and len(group_limit) <= 9),
            "OVERRIDE_GROUP_LIMIT",
        )
        config["cleaner"]["max_groups_per_run"] = (
            None if group_limit == "unlimited" else int(group_limit)
        )
    for name, keys in NUMERIC_OVERRIDES.items():
        raw = env.get(name, "")
        if raw == "":
            continue
        # Explicit decimal, nonnegative number. Reject NaN/Inf, booleans,
        # locale commas, expressions, and scientific notation in GUI values.
        require(
            isinstance(raw, str) and re.fullmatch(r"\d+(?:\.\d+)?", raw) is not None,
            "OVERRIDE_NUMBER:" + name,
        )
        number = float(raw)
        require(math.isfinite(number), "OVERRIDE_NUMBER:" + name)
        target = config
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = number
    log_level = env.get("SEEDRELAY_LOG_LEVEL", "").strip()
    if log_level:
        config["logging"]["level"] = log_level
    for env_name, ret_key in (
        ("SEEDRELAY_LOG_RETENTION_DAYS", "logs_days"),
        ("SEEDRELAY_CLEANER_REPORT_RETENTION_DAYS", "cleaner_reports_days"),
        ("SEEDRELAY_NOTIFICATION_SENT_RETENTION_DAYS", "sent_notifications_days"),
    ):
        raw_days = env.get(env_name, "").strip()
        if raw_days:
            require(
                re.fullmatch(r"[1-9][0-9]*", raw_days) is not None and len(raw_days) <= 4,
                "OVERRIDE_RETENTION:" + env_name,
            )
            config["retention"][ret_key] = int(raw_days)
    return config


def load(filename, environ=None):
    p = Path(filename)
    require(p.is_file() and not p.is_symlink() and p.stat().st_size < 65536, "CONFIG_FILE")
    c = apply_overrides(json.loads(p.read_text()), p, environ)
    require(
        set(c)
        == {
            "schema",
            "state",
            "pim_enabled",
            "notifications",
            "mount_contract",
            "pins",
            "native_roots",
            "mappings",
            "qbit",
            "arr",
            "cleaner",
            "late_crossseed",
            "logging",
            "retention",
            "timezone",
        },
        "CONFIG_FIELDS",
    )
    log_cfg = c["logging"]
    require(
        isinstance(log_cfg, dict)
        and set(log_cfg) == {"level"}
        and isinstance(log_cfg["level"], str)
        and log_cfg["level"].strip().upper() in ("DEBUG", "INFO", "WARN", "WARNING", "ERROR"),
        "INVALID_LOG_LEVEL",
    )
    log_cfg["level"] = (
        "WARN"
        if log_cfg["level"].strip().upper() == "WARNING"
        else log_cfg["level"].strip().upper()
    )
    ret_cfg = c["retention"]
    require(
        isinstance(ret_cfg, dict)
        and set(ret_cfg)
        == {
            "logs_days",
            "cleaner_reports_days",
            "sent_notifications_days",
            "jsonl_max_bytes",
            "jsonl_max_files",
        },
        "RETENTION_CONFIG",
    )
    for k in ("logs_days", "cleaner_reports_days", "sent_notifications_days"):
        require(type(ret_cfg[k]) is int and 1 <= ret_cfg[k] <= 3650, "RETENTION_CONFIG")
    require(
        type(ret_cfg["jsonl_max_bytes"]) is int
        and 65536 <= ret_cfg["jsonl_max_bytes"] <= 1073741824,
        "RETENTION_CONFIG",
    )
    require(
        type(ret_cfg["jsonl_max_files"]) is int and 1 <= ret_cfg["jsonl_max_files"] <= 50,
        "RETENTION_CONFIG",
    )
    require(c["schema"] == 2 and type(c["pim_enabled"]) is bool, "CONFIG_SCHEMA")
    require(
        isinstance(c["notifications"], dict)
        and set(c["notifications"]) == {"enabled", "provider"}
        and type(c["notifications"]["enabled"]) is bool
        and c["notifications"]["provider"] == "unraid",
        "NOTIFICATIONS_CONFIG",
    )
    late = c["late_crossseed"]
    require(
        isinstance(late, dict)
        and set(late)
        == {"enabled", "dry_run", "interval_minutes", "max_changes_per_run", "min_age_seconds"}
        and type(late["enabled"]) is bool
        and type(late["dry_run"]) is bool
        and type(late["interval_minutes"]) is int
        and 5 <= late["interval_minutes"] <= 1440
        and type(late["max_changes_per_run"]) is int
        and 1 <= late["max_changes_per_run"] <= 5
        and type(late["min_age_seconds"]) is int
        and 300 <= late["min_age_seconds"] <= 86400,
        "LATE_CROSSSEED_CONFIG",
    )
    if late["enabled"]:
        require(c["pim_enabled"], "LATE_REQUIRES_PIM")
        # The very same policy file feeds the PIM post-commit category logic.
        # Fail configuration validation rather than silently picking another file.
        policy_name = (os.environ if environ is None else environ).get(
            "PIM_POST_IMPORT_CATEGORIES_FILE", ""
        )
        require(bool(policy_name), "LATE_POLICY_REQUIRED")
        policy_file = Path(policy_name)
        require(
            policy_file.is_absolute()
            and policy_file.is_relative_to(Path(filename).parent)
            and policy_file.is_file()
            and not policy_file.is_symlink()
            and policy_file.stat().st_size <= 8192,
            "LATE_POLICY_FILE",
        )
    absolute(c["state"])
    ZoneInfo(c["timezone"])
    require(
        c["mount_contract"]
        == {
            "version": 1,
            "arrCannotAccessPinDirectories": True,
            "qbitPinsReadOnlyAtSamePaths": True,
            "completeReferenceRoots": True,
        },
        "MOUNT_CONTRACT_REQUIRED",
    )
    require(set(c["mappings"]) == {"qbittorrent", "radarr", "sonarr"}, "MAPPING_APPS")
    for value in c["mappings"].values():
        pairs(value)
    require(isinstance(c["native_roots"], list) and c["native_roots"], "NATIVE_ROOTS")
    for root in c["native_roots"]:
        absolute(root)
    for a in c["native_roots"]:
        require(
            sum(inside(a, b) or inside(b, a) for b in c["native_roots"]) == 1, "NATIVE_ROOT_OVERLAP"
        )
    require(set(c["arr"]) == {"radarr", "sonarr"}, "ARR_REQUIRED")
    for conn in [c["qbit"], *c["arr"].values()]:
        u = urlsplit(conn["base"])
        require(
            u.scheme in ("http", "https")
            and u.hostname
            and not u.username
            and u.path in ("", "/")
            and not u.query
            and not u.fragment,
            "API_BASE",
        )
        absolute(conn["secretFile"])
    require(isinstance(c["qbit"]["username"], str) and c["qbit"]["username"], "QBIT_USERNAME")
    policy = c["cleaner"]
    require(
        set(policy)
        == {
            "enabled",
            "dry_run",
            "schedule",
            "min_ratio",
            "ratio_operator",
            "min_seed_days",
            "seed_days_operator",
            "current",
            "superseded",
            "protect_categories",
            "keep_hashes",
            "max_groups_per_run",
            "orphans",
            "scan_entries",
            "scan_seconds",
        },
        "CLEANER_FIELDS",
    )
    require(all(type(policy[k]) is bool for k in ("enabled", "dry_run", "orphans")), "POLICY_BOOL")
    require(re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", policy["schedule"]), "SCHEDULE")
    for kind in ("current", "superseded"):
        require(
            isinstance(policy[kind], dict)
            and not set(policy[kind])
            - {"min_ratio", "min_seed_days", "ratio_operator", "seed_days_operator"},
            "POLICY_OVERRIDE",
        )
        effective = {**policy, **policy[kind]}
        for key in ("min_ratio", "min_seed_days"):
            v = effective[key]
            require(type(v) in (float, int) and math.isfinite(v) and v >= 0, "POLICY_THRESHOLD")
        require(
            effective["ratio_operator"] in (">", ">=")
            and effective["seed_days_operator"] in (">", ">="),
            "POLICY_OPERATOR",
        )
    for key in ("scan_entries", "scan_seconds"):
        require(type(policy[key]) is int and policy[key] > 0, "POLICY_LIMIT")
    limit = policy["max_groups_per_run"]
    require(limit is None or (type(limit) is int and limit > 0), "POLICY_LIMIT")
    # Ratio zero and age zero together remove both retention thresholds.
    # Allow inspection under dry-run; prohibit live torrent deletion.
    if policy["enabled"] and not policy["dry_run"]:
        for kind in ("current", "superseded"):
            effective = {**policy, **policy[kind]}
            require(
                effective["min_ratio"] > 0 or effective["min_seed_days"] > 0,
                "ZERO_RETENTION_LIVE_FORBIDDEN:" + kind.upper(),
            )
    require(
        all(
            isinstance(policy[k], list) and all(isinstance(v, str) for v in policy[k])
            for k in ("keep_hashes", "protect_categories")
        ),
        "POLICY_EXCLUSIONS",
    )
    require(
        all(re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", h) for h in policy["keep_hashes"]),
        "POLICY_HASH",
    )
    pins = c["pins"]
    require(pins["schemaVersion"] == 1 and pins["stores"] and pins["mediaRoots"], "PINS_CONFIG")
    logical = [pins["downloadsRoot"], *pins["mediaRoots"], *[s["root"] for s in pins["stores"]]]
    for root in logical:
        absolute(root)
        require(
            sum(inside(root, b) or inside(b, root) for b in logical) == 1, "LOGICAL_ROOT_OVERLAP"
        )
    for store in pins["stores"]:
        require(store["mediaRoot"] in pins["mediaRoots"] and store["backends"], "STORE_MEDIA")
        for backend in store["backends"]:
            for key in ("mediaRoot", "pinRoot"):
                absolute(backend[key])
                require(
                    any(inside(backend[key], r) for r in c["native_roots"]),
                    "BACKEND_OUTSIDE_NATIVE",
                )
            media_disks = [n for n in c["native_roots"] if inside(backend["mediaRoot"], n)]
            pin_disks = [n for n in c["native_roots"] if inside(backend["pinRoot"], n)]
            require(
                len(media_disks) == len(pin_disks) == 1 and media_disks == pin_disks,
                "PIN_MEDIA_DIFFERENT_DISK",
            )
            require(
                not (
                    inside(backend["pinRoot"], backend["mediaRoot"])
                    or inside(backend["mediaRoot"], backend["pinRoot"])
                ),
                "PIN_MEDIA_OVERLAP",
            )
    merged = {}
    for app in c["arr"]:
        for remote, local in c["mappings"][app]:
            require(remote not in merged or merged[remote] == local, "PIM_ARR_NAMESPACE_CONFLICT")
            merged[remote] = local
    require(pins.get("downloadBackends"), "DOWNLOAD_BACKENDS")
    for root in pins["downloadBackends"]:
        absolute(root)
        require(any(inside(root, r) for r in c["native_roots"]), "DOWNLOAD_OUTSIDE_NATIVE")
    # The proven PIM engine resolves its download symlinks in the qBit namespace.
    require(
        [pins["downloadsRoot"], pins["downloadsRoot"]] in c["mappings"]["qbittorrent"],
        "QBIT_SHARED_DOWNLOAD_PATH_REQUIRED",
    )
    for s in pins["stores"]:
        require(
            [s["root"], s["root"]] in c["mappings"]["qbittorrent"], "QBIT_SHARED_PIN_PATH_REQUIRED"
        )
    for app in c["arr"]:
        for _, local in c["mappings"][app]:
            require(
                any(inside(local, r) for r in pins["mediaRoots"]), "ARR_MAPPING_OUTSIDE_LIBRARY"
            )
    forbidden_secret_roots = [c["state"], *c["native_roots"], *logical]
    for conn in [c["qbit"], *c["arr"].values()]:
        require(
            not any(inside(conn["secretFile"], root) for root in forbidden_secret_roots),
            "SECRET_PATH_UNSAFE",
        )
    # SeedRelay V2 has no runtime external-writer exclusion fence (qBit, Arr,
    # and cross-seed remain running; stat then unlink cannot prove identity
    # under concurrent mutation). Administrative config assertions are never a
    # runtime fence: qBit deregistration (deleteFiles=false) is operational,
    # while disk unlink remains blocked in cleaning.py without ExternalExclusionContract.
    return c


def secret(filename):
    absolute(filename)
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        raise Block("SECRET_FILE") from None
    try:
        st = os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and st.st_size <= 4096, "SECRET_FILE")
        raw = os.read(fd, 4097)
    except OSError:
        raise Block("SECRET_FILE") from None
    finally:
        os.close(fd)
    require(len(raw) <= 4096, "SECRET_FILE")
    try:
        value = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise Block("SECRET_VALUE") from None
    require(value and "\n" not in value and "\r" not in value, "SECRET_VALUE")
    return value
