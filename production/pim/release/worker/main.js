"use strict";
const fs = require("node:fs"),
  path = require("node:path"),
  { fork } = require("node:child_process");
const { Queue } = require("./queue");
const {settings: lateSettings, reconcileLate} = require("../shared/late-crossseed");
function engine(job, root) {
  return new Promise((resolve) => {
    const child = fork(path.join(__dirname, "engine.js"), [], {
      env: { ...process.env, MIGRATOR_BASE: "/pim-state/" + job.app },
      stdio: ["ignore", "inherit", "inherit", "ipc"],
    });
    let result;
    child.on("message", (r) => {
      result = r;
    });
    child.on("error", () => {
      result = { status: "FATAL", code: "ENGINE_PROCESS_ERROR" };
    });
    child.on("exit", (code) =>
      resolve(
        code === 0 && result
          ? result
          : { status: "FATAL", code: "ENGINE_INTERRUPTED" },
      ),
    );
    child.send({ job, root });
  });
}
async function run(root, execute = engine, options = {}) {
  const q = new Queue(root);
  // Independent of Cleaner and import events: scan only while PIM is idle.
  // No extra cron or daemon, and no scan during a PIM transaction.
  let nextLateAt = Date.now() + 60_000;
  let wake = null,
    stopping = false,
    watchError = null;
  const notify = () => {
    if (wake) {
      const f = wake;
      wake = null;
      f();
    }
  };
  // Watch before the initial reconciliation: an import during startup is retained.
  const watcher = fs.watch(path.join(root, "events"), (event, name) => {
    try {
      if (name) q.ingest(name.toString());
      else q.reconcile();
      notify();
    } catch (e) {
      watchError = e;
      notify();
    }
  });
  watcher.on("error", (e) => {
    watchError = e;
    notify();
  });
  const stop = () => {
    stopping = true;
    notify();
  };
  process.on("SIGTERM", stop);
  process.on("SIGINT", stop);
  try {
    q.reconcile();
    while (!stopping) {
      if (watchError) throw watchError;
      const selected = performance.now(),
        job = q.next();
      if (job) {
        const batch = q.claim(job),
          selectionMs = performance.now() - selected;
        const result = await execute(batch, root);
        fs.appendFileSync(
          path.join(root, "logs", "worker.jsonl"),
          JSON.stringify({
            time: new Date().toISOString(),
            job: job.id,
            result,
            selectionMs,
          }) + "\n",
          { mode: 0o660 },
        );
        if (result.status === "FATAL")
          throw Error("RECOVERY_REQUIRED:" + result.code);
        q.finish(job, result);
        await new Promise(setImmediate);
        continue;
      }
      if (options.once) break;
      if (Date.now() >= nextLateAt) {
        let interval = 30 * 60_000;
        try {
          const config = lateSettings();
          interval = config.intervalMinutes * 60_000;
          if (config.enabled) {
            const result = await (options.reconcileLate || reconcileLate)({
              settings:config,
            });
            fs.appendFileSync(path.join(root,"logs","late-crossseed.jsonl"),
              JSON.stringify({time:new Date().toISOString(),...result})+"\n",
              {mode:0o660});
          }
        } catch (error) {
          fs.appendFileSync(path.join(root,"logs","late-crossseed.jsonl"),
            JSON.stringify({time:new Date().toISOString(),status:"REVIEW_REQUIRED",
              code:error.code||"LATE_RECONCILE_FAILED"})+"\n",
            {mode:0o660});
        } finally {
          nextLateAt = Date.now() + interval;
        }
        continue;
      }
      await new Promise((resolve) => {
        let timer;
        wake = () => {
          clearTimeout(timer);
          resolve();
        };
        const at = Math.min(q.deadline(),nextLateAt);
        if (Number.isFinite(at))
          timer = setTimeout(
            () => {
              wake = null;
              resolve();
            },
            Math.max(1, Math.min(2147483647, at - Date.now())),
          );
      });
    }
  } finally {
    watcher.close();
    process.off("SIGTERM", stop);
    process.off("SIGINT", stop);
  }
  return q;
}
if (require.main === module)
  run(process.env.PIM_QUEUE || "/queue").catch((e) => {
    console.error(
      JSON.stringify({ status: "STOPPED_FOR_RECOVERY", code: e.message }),
    );
    process.exitCode = 1;
  });
module.exports = { run, engine };
