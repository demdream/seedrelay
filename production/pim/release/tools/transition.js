"use strict";
// Offline transfer under the existing PIM host lock; source events are retained.
const fs = require("node:fs"),
  path = require("node:path");
const { Queue, read, sha, fields } = require("../worker/queue"),
  durable = require("../shared/durable");
function assert(x, m) {
  if (!x) throw Error(m);
}
function canonical(raw, app) {
  const f = {};
  for (const l of raw.toString().split("\n")) {
    const i = l.indexOf("=");
    if (i > 0 && l.startsWith(app + "_")) {
      assert(!Object.hasOwn(f, l.slice(0, i)), "DUPLICATE_FIELD");
      f[l.slice(0, i)] = l.slice(i + 1);
    }
  }
  const prefix = app === "sonarr" ? "series" : "movie",
    file = app === "sonarr" ? "episode" : "movie";
  const keys = [
    "eventtype",
    prefix + "_id",
    prefix + "_title",
    file + "file_id",
    file + "file_path",
    file + "file_sourcepath",
    "download_id",
    "isupgrade",
  ];
  if (app === "sonarr") keys.push("episodefile_episodeids");
  return Buffer.from(
    keys
      .map((k) => app + "_" + k)
      .sort()
      .map((k) => k + "=" + (f[k] || ""))
      .join("\n") + "\n",
  );
}
function put(file, bytes) {
  if (fs.existsSync(file)) {
    assert(read(file).equals(bytes), "EVENT_COLLISION");
    return;
  }
  const tmp = file + ".transfer";
  const fd = fs.openSync(tmp, "wx", 0o660);
  try {
    fs.writeFileSync(fd, bytes);
    fs.fsyncSync(fd);
  } finally {
    fs.closeSync(fd);
  }
  durable.rename(tmp, file);
}
function transfer(home, root, apps) {
  const journal = path.join(root, "transition.json");
  const prior = fs.existsSync(journal) ? JSON.parse(read(journal)) : null;
  if (prior) {
    assert(prior.phase === "prepared", "TRANSFER_ALREADY_COMPLETED");
    assert(
      JSON.stringify(prior.apps) === JSON.stringify(apps),
      "TRANSFER_PATHS_CHANGED",
    );
  }
  const q = new Queue(root);
  q.reconcile();
  if (!prior) assert(!q.jobs.size, "TARGET_QUEUE_NOT_EMPTY");
  const common = [];
  for (const p of fs.readdirSync(path.join(home, "queue/pending"))) {
    if (p.endsWith(".json"))
      common.push(JSON.parse(read(path.join(home, "queue/pending", p))));
  }
  const records = [];
  for (const app of ["radarr", "sonarr"])
    for (const name of fs
      .readdirSync(path.join(apps[app], "queue"))
      .filter((n) => n.endsWith(".import"))) {
      assert(/^[A-Za-z0-9_.-]+$/.test(name), "UNSAFE_LEGACY_EVENT");
      const file = path.join(apps[app], "queue", name),
        raw = read(file),
        bytes = canonical(raw, app),
        event = app + "-" + sha(bytes) + ".import";
      records.push({
        app,
        name,
        event,
        originalSha256: sha(raw),
        rawBase64: raw.toString("base64"),
        canonical: bytes.toString("base64"),
      });
    }
  if (prior)
    assert(
      JSON.stringify(prior.records) === JSON.stringify(records),
      "LEGACY_QUEUE_CHANGED_DURING_TRANSFER",
    );
  else
    durable.json(journal, {
      phase: "prepared",
      apps,
      records,
      createdAt: new Date().toISOString(),
    });
  for (const r of records) {
    put(path.join(root, "events", r.event), Buffer.from(r.canonical, "base64"));
    q.ingest(r.event);
    const j = q.jobs.get(q.owners.get(r.event));
    assert(j, "TRANSFER_JOB_MISSING");
    const d = common.find(
      (d) => d.app === r.app && (d.events || []).some((e) => e.name === r.name),
    );
    const retries = path.join(home, "runtime", r.app, "state/active-retries");
    let legacy = [];
    if (fs.existsSync(retries))
      legacy = fs
        .readdirSync(retries)
        .filter((n) => n.startsWith(r.app + "-" + r.name + "."))
        .map((n) => JSON.parse(read(path.join(retries, n))));
    if (d?.blocked || legacy.some((s) => s.status === "blocked")) {
      j.state = "BLOCKED";
      j.reason = d?.deferReason || "LEGACY_BLOCKED";
    }
    j.attempts = Math.max(
      j.attempts,
      d?.attempts || 0,
      ...legacy.map((s) => s.attempts || 0),
    );
    j.nextAttemptAt = Math.max(
      j.nextAttemptAt,
      1000 * (d?.deferUntil || 0),
      ...legacy.map((s) => s.nextAttemptAt || 0),
    );
    q.save(j);
  }
  durable.json(journal, {
    phase: "transferred",
    apps,
    records,
    createdAt: new Date().toISOString(),
  });
  return { events: records.length, jobs: q.jobs.size };
}
function rollback(root, home) {
  const j = JSON.parse(read(path.join(root, "transition.json")));
  assert(j.phase === "transferred", "TRANSFER_INCOMPLETE");
  const q = new Queue(root);
  q.reconcile();
  assert(
    ![...q.jobs.values()].some((j) => j.state === "RUNNING"),
    "RUNNING_JOB",
  );

  // Never restore a source media file or an old transaction snapshot. Only events.
  for (const [event, id] of q.owners) {
    const job = q.jobs.get(id),
      done = job.completed.includes(event),
      old = j.records.filter((r) => r.event === event);
    if (old.length) {
      for (const r of old) {
        const file = path.join(j.apps[r.app], "queue", r.name);
        if (done && fs.existsSync(file)) {
          assert(sha(read(file)) === r.originalSha256, "LEGACY_EVENT_CHANGED");
          const dst = path.join(
            j.apps[r.app],
            "processed/v34-completed",
            r.name,
          );
          durable.ensureDirectory(path.dirname(dst));
          put(dst, read(file));
          durable.unlink(file);
        }
      }
    } else if (!done) {
      put(
        path.join(j.apps[job.app], "queue", event),
        read(path.join(root, "events", event)),
      );
    }
  }
  // Recreate the legacy descriptor contract, including blocks and deadlines.
  const groups = new Map();
  for (const app of ["radarr", "sonarr"])
    for (const name of fs
      .readdirSync(path.join(j.apps[app], "queue"))
      .filter((n) => n.endsWith(".import"))) {
      const p = path.join(j.apps[app], "queue", name),
        raw = read(p),
        f = fields(canonical(raw, app)),
        h = f[app + "_download_id"];
      assert(h, "LEGACY_DOWNLOAD_ID_MISSING");
      const key = app + ":" + h.toLowerCase();
      const g = groups.get(key) || {
        id: sha(key),
        key,
        app,
        downloadId: h.toLowerCase(),
        events: [],
        retryPolicyVersion: 2,
        blocked: false,
        attempts: 0,
        deferUntil: 0,
      };
      const original = j.records.find((r) => r.app === app && r.name === name);
      const ev = original ? original.event : name;
      const owner = q.jobs.get(q.owners.get(ev));
      if (owner) {
        g.blocked ||= owner.state === "BLOCKED";
        g.attempts = Math.max(g.attempts, owner.attempts || 0);
        g.deferUntil = Math.max(
          g.deferUntil,
          (owner.nextAttemptAt || 0) / 1000,
        );
        if (owner.reason) g.deferReason = owner.reason;
      }
      const stat = fs.statSync(p);
      g.events.push({ name, sha256: sha(raw), mtime: stat.mtimeMs / 1000 });
      groups.set(key, g);
    }
  for (const g of groups.values()) {
    g.events.sort((a, b) => a.mtime - b.mtime || (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
    g.outcome = g.blocked ? "BLOCKED" : "DEFERRED";
    durable.json(path.join(home, "queue/pending", g.id + ".json"), g);
  }
  return {
    eventsPreserved: true,
    blockedGroups: [...groups.values()].filter((g) => g.blocked).length,
    servicesEnabled: false,
  };
}
if (require.main === module) {
  try {
    assert(process.env.PIM_TRANSITION_LOCKED === "1", "HOST_LOCK_REQUIRED");
    const [mode, home, root, radarr, sonarr] = process.argv.slice(2);
    assert(
      !fs.existsSync(path.join(home, "ENABLED")) &&
        !fs.existsSync(path.join(home, "ENABLED-V34")),
      "BOTH_VERSIONS_MUST_BE_PAUSED",
    );
    console.log(
      JSON.stringify(
        mode === "import"
          ? transfer(home, root, { radarr, sonarr })
          : mode === "rollback"
            ? rollback(root, home)
            : (() => {
                throw Error("INVALID_MODE");
              })(),
      ),
    );
  } catch (e) {
    console.error(e.message);
    process.exitCode = 1;
  }
}
module.exports = { transfer, rollback, canonical };
