"use strict";
const fs = require("node:fs"),
  path = require("node:path");
const { read, sha, fields } = require("./queue");
const {loadPolicy, retire} = require("../shared/seed-category");
async function execute(job, root, dependencies = {}) {
  const core =
    dependencies.core ||
    require(
      "../runtime/" +
        job.app +
        "/" +
        (job.app === "sonarr" ? "active-core-v2.1" : "active-core"),
    );
  const folder = job.app === "sonarr" ? "transactions-v2" : "transactions";
  const file = path.join(
    core.BASE,
    "state",
    folder,
    "v34-" + job.txId + ".json",
  );
  try {
    const api = dependencies.api || (await core.qbit());
    const queued = job.batch.map((name) => {
      const raw = read(path.join(root, "events", name));
      if (name !== job.app + "-" + sha(raw) + ".import")
        throw Error("EVENT_HASH_MISMATCH");
      const event = core.normalizeEvent(raw.toString());
      if (event.app !== job.app) throw Error("EVENT_APP_MISMATCH");
      return {
        queueName: name,
        queueHash: sha(raw),
        rawBase64: raw.toString("base64"),
        eventFile: path.join(root, "events", name),
        event,
      };
    });
    let tx = fs.existsSync(file) ? JSON.parse(read(file, 63_999_999)) : null;
    if (tx?.phase === "manual-recovery-required")
      return { status: "FATAL", code: "MANUAL_RECOVERY_REQUIRED" };
    if (tx?.phase === "rolled-back")
      return { status: "BLOCKED", code: "ROLLED_BACK_REQUIRES_REVIEW" };
    if (tx && tx.pinStorageVersion !== 2)
      throw Error("LEGACY_TRANSACTION_REQUIRES_REVIEW");
    if (job.app === "radarr") {
      if (queued.length !== 1) throw Error("RADARR_EVENT_SET_INVALID");
      if (tx && tx.phase !== "done")
        tx = await core.finishTransaction(tx, file, api);
      else if (!tx) tx = await core.migrate(queued[0].event, api, file);
    } else {
      const batch =
        dependencies.batch || require("../runtime/sonarr/sonarr-batch-v2.1");
      const hashes = new Set(
        queued.map((q) => q.event.downloadId.toLowerCase()),
      );
      if (hashes.size !== 1) throw Error("SONARR_IDENTITY_SET_INVALID");
      if (!tx)
        tx = await batch.prepareBatch(api, [...hashes][0], file, {
          ...dependencies.options,
          queued,
        });
      if (tx.phase !== "done")
        tx = await batch.finishBatch(tx, file, api, dependencies.options);
    }
    if (tx.phase !== "done") throw Error("TRANSACTION_NOT_DONE");
    // Optional post-commit qBittorrent retirement. Never fail or replay the
    // completed media transaction due to a category API failure.
    let category;
    try {
      const policy = dependencies.categoryPolicy === undefined
        ? loadPolicy(process.env.PIM_POST_IMPORT_CATEGORIES_FILE)
        : dependencies.categoryPolicy;
      category = await retire(tx, job.app, api, policy, {
        pinConfig: dependencies.pinConfig,
      });
    } catch (error) {
      category = {status: "PENDING_REVIEW", code: error.code || "POST_IMPORT_CATEGORY_ERROR"};
      console.error(JSON.stringify({status: "post-import-category-review", app: job.app, code: category.code}));
    }
    return { status: "DONE", transaction: file, ...(category?.status === "DISABLED" ? {} : {category}) };
  } catch (e) {
    // The preserved journal, not the exception text, decides whether other jobs
    // may run. Do not retry hashes when a transaction can be resumed.
    const current = fs.existsSync(file) ? JSON.parse(read(file, 63_999_999)) : null;
    if (current && !["done", "rolled-back"].includes(current.phase))
      return { status: "FATAL", code: e.code || e.message, transaction: file };
    if (current?.phase === "done") return { status: "DONE", transaction: file };
    return { status: "BLOCKED", code: e.code || e.message };
  }
}
if (require.main === module) {
  process.on("message", async ({ job, root }) => {
    try {
      const result = await execute(job, root);
      process.send(result, () => process.disconnect());
    } catch (e) {
      process.send({ status: "FATAL", code: e.code || e.message }, () =>
        process.disconnect(),
      );
    }
  });
}
module.exports = { execute };
