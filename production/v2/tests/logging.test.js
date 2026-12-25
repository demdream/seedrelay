"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const crypto = require("node:crypto");
const { spawnSync } = require("node:child_process");

const ROOT = path.resolve(__dirname, "../../..");
const { runTick } = require("../tick");
const { logEvent, sanitizeValue, safeErrorCode } = require("../logger");

function sha(x) {
  return crypto.createHash("sha256").update(x).digest("hex");
}

test("logger sanitizes media names, paths, URLs, secrets, and log injection even in DEBUG", () => {
  const rec = sanitizeValue({
    title: "Private.Movie.2026",
    source: "/data/Private.Movie.2026.mkv",
    url: "http://admin:secret@qbittorrent:8080/api/v2",
    note: 'err\n{"event":"injected"}\r\n/storage/disk1/secret.mkv',
  });
  assert.equal(rec.title, "[REDACTED]");
  assert.equal(rec.source, "[REDACTED]");
  assert.equal(rec.url, "[REDACTED]");
  assert.ok(!rec.note.includes("\n"));
  assert.ok(!rec.note.includes("/storage/disk1"));
  assert.equal(safeErrorCode(new Error("http://user:pass@radarr:7878 /media/x")), "Error");
  assert.equal(safeErrorCode({ code: "QBIT_AUTH_FAILED" }), "QBIT_AUTH_FAILED");
});

test("tick.js logs structured pim_job_start and pim_job_end for Radarr and Sonarr without leaks", async (t) => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "sr-pim-log-"));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const qroot = path.join(tmp, "queue");
  const state = path.join(tmp, "state");
  fs.mkdirSync(path.join(qroot, "events"), { recursive: true });

  for (const [app, extra] of [
    ["radarr", "radarr_movie_id=42\nradarr_movie_title=TopSecretMovie\n"],
    ["sonarr", "sonarr_series_id=77\nsonarr_series_title=TopSecretShow\n"],
  ]) {
    const raw = Buffer.from(
      `${app}_eventtype=Download\n${extra}${app}_download_id=${"a".repeat(40)}\n`
    );
    const name = `${app}-${sha(raw)}.import`;
    fs.writeFileSync(path.join(qroot, "events", name), raw);
  }

  const captured = [];
  const origWrite = process.stdout.write.bind(process.stdout);
  process.stdout.write = (chunk, ...rest) => {
    captured.push(String(chunk));
    return true;
  };
  try {
    const r1 = await runTick(qroot, state, {
      execute: async () => ({ status: "DONE" }),
    });
    const r2 = await runTick(qroot, state, {
      execute: async () => ({ status: "DONE" }),
    });
    assert.equal(r1.status, "DONE");
    assert.equal(r2.status, "DONE");
  } finally {
    process.stdout.write = origWrite;
  }

  const joined = captured.join("");
  assert.ok(!joined.includes("TopSecretMovie"));
  assert.ok(!joined.includes("TopSecretShow"));
  assert.ok(!joined.includes("a".repeat(40)));
  const events = joined
    .trim()
    .split("\n")
    .map((l) => JSON.parse(l));
  const apps = events.filter((e) => e.event === "pim_job_end").map((e) => e.app);
  assert.deepEqual(apps.sort(), ["radarr", "sonarr"]);
  for (const e of events) {
    assert.ok(e.ts && e.level && e.component === "pim");
    if (e.event === "pim_job_end") {
      assert.equal(typeof e.duration_ms, "number");
      assert.equal(e.status, "DONE");
      assert.ok(typeof e.correlation_id === "string" && e.correlation_id.length === 16);
    }
  }
});

test("logEvent respects SEEDRELAY_LOG_LEVEL", () => {
  const prev = process.env.SEEDRELAY_LOG_LEVEL;
  process.env.SEEDRELAY_LOG_LEVEL = "WARN";
  try {
    assert.equal(logEvent("pim", "debug_msg", {}, "DEBUG"), false);
    assert.equal(logEvent("pim", "info_msg", {}, "INFO"), false);
  } finally {
    if (prev === undefined) delete process.env.SEEDRELAY_LOG_LEVEL;
    else process.env.SEEDRELAY_LOG_LEVEL = prev;
  }
});
