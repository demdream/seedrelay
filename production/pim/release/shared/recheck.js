'use strict';
const {setTimeout: sleep} = require('node:timers/promises');
function fail(code) { throw Object.assign(new Error(code), {code}); }

// A 100% sample can predate the POST. Require an actual checking state for
// each expected hash, followed by a complete, stable snapshot of the same set.
async function recheck(api, hashes, timeout = 7200000) {
  const expected = new Set(hashes), seen = new Set();
  if (!expected.size || expected.size !== hashes.length) fail('INVALID_RECHECK_SET');
  const deadline = performance.now() + timeout;
  let poll = 0, staleSince = performance.now();
  while (performance.now() < deadline) {
    const ts = await api.call('/torrents/info', {hashes: hashes.join('|')});
    if (!Array.isArray(ts) || ts.length !== expected.size ||
        ts.some(t => !expected.has(t.hash)) || new Set(ts.map(t => t.hash)).size !== expected.size)
      fail('TORRENT_DISAPPEARED');
    let busy = false;
    for (const t of ts) {
      if (/^checking(UP|DL)$/i.test(t.state)) {
        seen.add(t.hash);
        busy = true;
      } else if (/^(queuedForChecking|checkingResumeData)$/i.test(t.state)) {
        seen.delete(t.hash);
        busy = true;
      } else if (!/^(paused|stopped|stalled|forced|queued)UP$|^uploading$/i.test(t.state) ||
                 t.progress !== 1 || (t.amount_left != null && t.amount_left !== 0)) {
        fail('RECHECK_NOT_COMPLETE');
      }
    }
    if (!busy && seen.size === expected.size) return;
    // Do not occupy the global lock for two hours on stale 100% samples.
    if (busy) staleSince = performance.now();
    else if (performance.now() - staleSince >= 30000) fail('RECHECK_NOT_OBSERVED');
    await sleep(Math.min(poll++ < 50 ? 100 : 1000, Math.max(0, deadline - performance.now())));
  }
  fail('RECHECK_TIMEOUT');
}
module.exports = {recheck};
