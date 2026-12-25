"use strict";
const fs = require("node:fs"),
  path = require("node:path"),
  crypto = require("node:crypto");
const durable = require("../shared/durable");
const sha = (x) => crypto.createHash("sha256").update(x).digest("hex");
const safe = /^(radarr|sonarr)-[a-f0-9]{64}\.import$/;
function read(file, limit = 1048576) {
  const s = fs.lstatSync(file);
  if (!s.isFile() || s.size > limit) throw Error("UNSAFE_QUEUE_FILE");
  return fs.readFileSync(file);
}
function fields(raw) {
  const out = {};
  for (const l of raw.toString().split("\n")) {
    if (!l) continue;
    const i = l.indexOf("=");
    if (i < 1 || Object.hasOwn(out, l.slice(0, i)))
      throw Error("MALFORMED_EVENT");
    out[l.slice(0, i)] = l.slice(i + 1);
  }
  return out;
}
// Heap entries are versioned: changing one job never rebuilds the queue.
class Heap {
  constructor() {
    this.a = [];
  }
  less(a, b) {
    return a.at < b.at || (a.at === b.at && a.seq < b.seq);
  }
  push(v) {
    const a = this.a;
    let i = a.length;
    a.push(v);
    while (i) {
      const p = (i - 1) >> 1;
      if (!this.less(v, a[p])) break;
      a[i] = a[p];
      i = p;
    }
    a[i] = v;
  }
  pop() {
    const a = this.a;
    if (!a.length) return;
    const v = a[0],
      last = a.pop();
    if (a.length) {
      let i = 0;
      while (i * 2 + 1 < a.length) {
        let c = i * 2 + 1;
        if (c + 1 < a.length && this.less(a[c + 1], a[c])) c++;
        if (!this.less(a[c], last)) break;
        a[i] = a[c];
        i = c;
      }
      a[i] = last;
    }
    return v;
  }
}
class Queue {
  constructor(root) {
    this.root = root;
    this.jobs = new Map();
    this.owners = new Map();
    this.heap = new Heap();
    this.seq = 0;
    for (const d of ["events", "jobs", "logs"])
      durable.ensureDirectory(path.join(root, d));
    for (const name of fs.readdirSync(path.join(root, "jobs"))) {
      // An interrupted durable.json may leave an uncommitted sibling.
      // Keep it for inspection. Only the atomically renamed job is authoritative.
      if (/^[a-f0-9]{64}\.json\.[1-9]\d{0,9}\.[a-f0-9]{16}\.tmp$/.test(name)) {
        const st = fs.lstatSync(path.join(root, "jobs", name));
        if (st.isFile() && st.nlink === 1 && st.size <= 1048576) continue;
      }
      if (!/^[a-f0-9]{64}\.json$/.test(name)) throw Error("UNKNOWN_JOB_FILE");
      const j = JSON.parse(read(path.join(root, "jobs", name)));
      if (
        j.id + ".json" !== name ||
        !Array.isArray(j.events) ||
        !Array.isArray(j.completed) ||
        !["PENDING", "RUNNING", "DONE", "BLOCKED"].includes(j.state)
      )
        throw Error("JOB_CORRUPT");
      this.jobs.set(j.id, j);
      for (const e of j.events) {
        if (!safe.test(e)) throw Error("EVENT_PATH_UNSAFE");
        this.owners.set(e, j.id);
      }
      this.schedule(j);
    }
    if ([...this.jobs.values()].filter((j) => j.state === "RUNNING").length > 1)
      throw Error("MULTIPLE_RUNNING_JOBS");
  }
  save(j) {
    durable.json(path.join(this.root, "jobs", j.id + ".json"), j, 1048576);
  }
  schedule(j) {
    j.version = (j.version || 0) + 1;
    if (["PENDING", "RUNNING"].includes(j.state))
      this.heap.push({
        id: j.id,
        version: j.version,
        at: j.state === "RUNNING" ? -1 : j.nextAttemptAt || 0,
        seq: ++this.seq,
      });
  }
  ingest(name) {
    if (!safe.test(name) || this.owners.has(name)) return;
    const raw = read(path.join(this.root, "events", name)),
      app = name.split("-")[0];
    let error, group;
    try {
      if (name !== app + "-" + sha(raw) + ".import")
        throw Error("EVENT_HASH_MISMATCH");
      const f = fields(raw),
        h = (f[app + "_download_id"] || "").toLowerCase();
      if (!/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(h))
        throw Error("INVALID_DOWNLOAD_ID");
      if (!["Download", "Upgrade"].includes(f[app + "_eventtype"]))
        throw Error("NOT_IMPORT");
      const entity = f[app + (app === "sonarr" ? "_series_id" : "_movie_id")];
      if (!/^\d+$/.test(entity || "")) throw Error("INVALID_ENTITY");
      group =
        app === "sonarr" ? app + ":" + entity + ":" + h : app + ":" + sha(raw);
    } catch (e) {
      error = e.message;
      group = app + ":invalid:" + name;
    }
    const id = sha(group);
    let j = this.jobs.get(id);
    if (!j)
      j = {
        id,
        app,
        events: [],
        completed: [],
        state: "PENDING",
        attempts: 0,
        nextAttemptAt: 0,
        createdAt: Date.now(),
      };
    j.events.push(name);
    j.events.sort();
    this.owners.set(name, id);
    if (error) {
      j.state = "BLOCKED";
      j.reason = error;
    } else if (j.state !== "RUNNING") {
      // A real new event can complete a multi-episode set; it cannot dismiss a
      // safety block or an unresolved transaction.
      if (
        j.state !== "BLOCKED" ||
        [
          "TORRENT_MEDIA_EVENT_SET_MISMATCH",
          "NO_SONARR_EVENTS_FOR_DOWNLOAD",
        ].includes(j.reason)
      ) {
        j.state = "PENDING";
        j.attempts = 0;
        j.nextAttemptAt = 0;
      }
    }
    this.jobs.set(id, j);
    this.save(j);
    this.schedule(j);
  }
  reconcile() {
    for (const name of fs.readdirSync(path.join(this.root, "events")))
      this.ingest(name);
  }
  next(now = Date.now()) {
    while (this.heap.a.length) {
      const e = this.heap.a[0],
        j = this.jobs.get(e.id);
      if (
        j.version !== e.version ||
        !["PENDING", "RUNNING"].includes(j.state)
      ) {
        this.heap.pop();
        continue;
      }
      if (e.at > now) return null;
      this.heap.pop();
      return j;
    }
    return null;
  }
  deadline() {
    while (this.heap.a.length) {
      const e = this.heap.a[0],
        j = this.jobs.get(e.id);
      if (j.version === e.version && ["PENDING", "RUNNING"].includes(j.state))
        return e.at;
      this.heap.pop();
    }
    return Infinity;
  }
  claim(j) {
    if (j.state !== "RUNNING") {
      j.batch = j.events.filter((e) => !j.completed.includes(e));
      j.txId = sha(j.id + "|" + j.batch.join("|"));
      j.state = "RUNNING";
      this.save(j);
    }
    return structuredClone(j);
  }
  finish(j, result) {
    if (result.status === "DONE") {
      j.completed = [...new Set([...j.completed, ...j.batch])];
      j.state = j.events.some((e) => !j.completed.includes(e))
        ? "PENDING"
        : "DONE";
      j.attempts = 0;
      j.nextAttemptAt = 0;
      delete j.reason;
      delete j.batch;
      delete j.txId;
    } else {
      j.reason = result.code || "ENGINE_FAILED";
      j.attempts++;
      const waiting = [
        "QBIT_NETWORK_ERROR",
        "ARR_NETWORK_ERROR",
        "GROUP_NOT_READY",
        "MAIN_TORRENT_NOT_READY",
        "QBIT_STRUCTURE_CHANGED",
        "SONARR_OBSERVATION_RACE",
        "TORRENT_MEDIA_EVENT_SET_MISMATCH",
        "GROUP_HAS_UNREADABLE_SELECTED_FILES",
      ].includes(j.reason);
      j.state = waiting && j.attempts < 4 ? "PENDING" : "BLOCKED";
      j.nextAttemptAt =
        j.state === "PENDING"
          ? Date.now() + (j.reason === "GROUP_HAS_UNREADABLE_SELECTED_FILES"
            ? 15 * 60_000 : Math.min(300000, 1000 * 2 ** j.attempts))
          : 0;
    }
    if (
      [
        "TORRENT_MEDIA_EVENT_SET_MISMATCH",
        "NO_SONARR_EVENTS_FOR_DOWNLOAD",
      ].includes(j.reason) &&
      j.events.some((e) => !j.completed.includes(e) && !j.batch.includes(e))
    ) {
      j.state = "PENDING";
      j.attempts = 0;
      j.nextAttemptAt = 0;
    }
    j.updatedAt = Date.now();
    this.save(j);
    this.schedule(j);
  }
}
module.exports = { Queue, fields, read, sha, Heap };
