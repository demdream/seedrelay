"use strict";
// Structured, sanitized JSON-line logging for SeedRelay V2 Node children.

const LEVELS = {
  DEBUG: 10,
  INFO: 20,
  WARN: 30,
  WARNING: 30,
  ERROR: 40,
};

const NORMALIZED = {
  10: "DEBUG",
  20: "INFO",
  30: "WARN",
  40: "ERROR",
};

const SENSITIVE_KEYS = new Set([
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
]);

const CTRL_RE = /[\x00-\x1f\x7f]+/g;
const URL_RE = /https?:\/\/[^\s"'<>]+/gi;
const PATH_RE = /(?<![A-Za-z0-9_])\/(?:[A-Za-z0-9._-]+\/)*[A-Za-z0-9._-]+/g;
const CODE_RE = /^[A-Z][A-Z0-9_]{1,60}(?::[A-Z0-9_]{1,40})?$/;

function normalizeLevel(raw) {
  if (typeof raw !== "string") return "INFO";
  const key = raw.trim().toUpperCase();
  return Object.hasOwn(LEVELS, key) ? NORMALIZED[LEVELS[key]] : "INFO";
}

function currentLevel() {
  return normalizeLevel(process.env.SEEDRELAY_LOG_LEVEL || "INFO");
}

function safeErrorCode(error) {
  if (!error) return "UNKNOWN_ERROR";
  const raw =
    typeof error === "string"
      ? error
      : error.code || error.message || error.name || "UNKNOWN_ERROR";
  const cleaned = String(raw).replace(CTRL_RE, " ").trim();
  if (CODE_RE.test(cleaned)) return cleaned;
  if (typeof error === "object" && error.name && /^[A-Za-z0-9_]{1,40}$/.test(error.name)) {
    return error.name;
  }
  return "ERROR";
}

function sanitizeValue(value, key = "", depth = 0) {
  if (depth > 4) return "[TRUNCATED]";
  if (key && SENSITIVE_KEYS.has(key.toLowerCase())) return "[REDACTED]";
  if (value === null || value === undefined) return value;
  const t = typeof value;
  if (t === "boolean" || t === "number") return Number.isFinite(value) || t === "boolean" ? value : null;
  if (t === "string") {
    let s = value.replace(CTRL_RE, " ").replace(URL_RE, "[REDACTED_URL]").replace(PATH_RE, "[REDACTED_PATH]");
    if (s.length > 200) s = s.slice(0, 200) + "...";
    return s;
  }
  if (Array.isArray(value)) {
    return value.slice(0, 20).map((item) => sanitizeValue(item, key, depth + 1));
  }
  if (t === "object") {
    const out = {};
    let count = 0;
    for (const [k, v] of Object.entries(value)) {
      if (count >= 32) break;
      const ks = String(k).replace(CTRL_RE, "_").slice(0, 64);
      out[ks] = sanitizeValue(v, ks, depth + 1);
      count++;
    }
    return out;
  }
  return sanitizeValue(String(value), key, depth + 1);
}

function logEvent(component, event, fields = {}, level = "INFO") {
  const lvl = normalizeLevel(level);
  const minLvl = currentLevel();
  if (LEVELS[lvl] < LEVELS[minLvl]) return false;
  const record = {
    ts: new Date().toISOString(),
    level: lvl,
    component: String(component).replace(CTRL_RE, "_").slice(0, 32),
    event: String(event).replace(CTRL_RE, "_").slice(0, 64),
  };
  for (const [k, v] of Object.entries(fields || {})) {
    const ks = String(k).replace(CTRL_RE, "_").slice(0, 64);
    record[ks] = sanitizeValue(v, ks);
  }
  const line = JSON.stringify(record) + "\n";
  if (LEVELS[lvl] >= 30) process.stderr.write(line);
  else process.stdout.write(line);
  return true;
}

module.exports = {
  LEVELS,
  normalizeLevel,
  currentLevel,
  safeErrorCode,
  sanitizeValue,
  logEvent,
};
