"""Structured, sanitized JSON-line logging for SeedRelay V2 (stdout/stderr)."""

import json
import os
import re
import sys
from datetime import datetime, timezone

VALID_LEVELS = {
    "DEBUG": 10,
    "INFO": 20,
    "WARN": 30,
    "WARNING": 30,
    "ERROR": 40,
}

NORMALIZED_LEVELS = {
    10: "DEBUG",
    20: "INFO",
    30: "WARN",
    40: "ERROR",
}

SENSITIVE_KEYS = frozenset(
    {
        "title",
        "name",
        "movie",
        "series",
        "release",
        "removed_names",
        "deleted_names",
        "save_path",
        "content_path",
        "source",
        "target",
        "pin",
        "path",
        "file",
        "url",
        "base",
        "username",
        "password",
        "secret",
        "secretfile",
        "token",
        "apikey",
        "api_key",
        "cookie",
        "sid",
        "hash",
        "infohash",
        "download_id",
        "hashes",
        "exception",
        "traceback",
        "stack",
    }
)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+")
_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,60}(?::[A-Z0-9_]{1,40})?$")

_FORCE_STDERR = False


def set_force_stderr(enabled: bool) -> None:
    """Route all log lines to stderr (used by CLI JSON commands validate/audit/resume)."""
    global _FORCE_STDERR
    _FORCE_STDERR = bool(enabled)


def normalize_level(raw) -> str:
    if not isinstance(raw, str):
        raise ValueError("INVALID_LOG_LEVEL")
    key = raw.strip().upper()
    if key not in VALID_LEVELS:
        raise ValueError("INVALID_LOG_LEVEL")
    return NORMALIZED_LEVELS[VALID_LEVELS[key]]


def current_level(config=None) -> str:
    env_raw = os.environ.get("SEEDRELAY_LOG_LEVEL", "").strip()
    if env_raw:
        try:
            return normalize_level(env_raw)
        except ValueError:
            return "INFO"
    if isinstance(config, dict):
        cfg_level = config.get("logging", {}).get("level")
        if isinstance(cfg_level, str):
            try:
                return normalize_level(cfg_level)
            except ValueError:
                return "INFO"
    return "INFO"


def safe_error_code(error) -> str:
    if isinstance(error, str):
        cleaned = _CTRL_RE.sub(" ", error).strip()
        return cleaned if _CODE_RE.fullmatch(cleaned) else "ERROR"
    value = str(error)
    return value if _CODE_RE.fullmatch(value) else type(error).__name__


def sanitize_value(value, key: str = "", depth: int = 0):
    if depth > 4:
        return "[TRUNCATED]"
    if key and key.lower() in SENSITIVE_KEYS:
        return "[REDACTED]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        s = _CTRL_RE.sub(" ", value)
        s = _URL_RE.sub("[REDACTED_URL]", s)
        s = _PATH_RE.sub("[REDACTED_PATH]", s)
        if len(s) > 200:
            s = s[:200] + "..."
        return s
    if isinstance(value, dict):
        out = {}
        for i, (k, v) in enumerate(value.items()):
            if i >= 32:
                break
            ks = _CTRL_RE.sub("_", str(k))[:64]
            out[ks] = sanitize_value(v, ks, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [sanitize_value(item, key, depth + 1) for item in value[:20]]
    return sanitize_value(str(value), key, depth + 1)


def log_event(
    component: str,
    event: str,
    *,
    level: str = "INFO",
    config=None,
    min_level: str | None = None,
    **fields,
) -> bool:
    lvl = normalize_level(level)
    threshold = normalize_level(min_level) if min_level else current_level(config)
    if VALID_LEVELS[lvl] < VALID_LEVELS[threshold]:
        return False
    record = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",  # noqa: UP017
        "level": lvl,
        "component": _CTRL_RE.sub("_", str(component))[:32],
        "event": _CTRL_RE.sub("_", str(event))[:64],
    }
    for k, v in fields.items():
        ks = _CTRL_RE.sub("_", str(k))[:64]
        record[ks] = sanitize_value(v, ks)
    stream = sys.stderr if (_FORCE_STDERR or VALID_LEVELS[lvl] >= 30) else sys.stdout
    stream.write(json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n")
    stream.flush()
    return True
