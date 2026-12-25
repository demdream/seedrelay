'use strict';
// Optional, post-commit only. Never changes files or replays uncertain API POSTs.
const fs = require('node:fs');
const path = require('node:path');

function issue(code) {
  const error = new Error(code);
  error.code = code;
  throw error;
}

function loadPolicy(filename) {
  const paths = filename
    ? [filename]
    : ['/pim-config/post-import-categories.json', '/config/post-import-categories.json'];
  const available = paths.filter(p => fs.existsSync(p));
  if (available.length === 0) return null;
  if (available.length !== 1) issue('POST_IMPORT_POLICY_NOT_UNIQUE');
  const file = available[0];
  if (!path.isAbsolute(file) || !fs.statSync(file).isFile() ||
      fs.lstatSync(file).isSymbolicLink() || fs.statSync(file).size > 8192)
    issue('POST_IMPORT_POLICY_FILE_INVALID');
  const p = JSON.parse(fs.readFileSync(file, 'utf8'));
  if (!p || p.schema !== 1 || typeof p.enabled !== 'boolean' ||
      !p.rules || Array.isArray(p.rules) || typeof p.rules !== 'object' ||
      Object.keys(p).sort().join(',') !== 'enabled,rules,schema')
    issue('POST_IMPORT_POLICY_SCHEMA');
  for (const [app, rule] of Object.entries(p.rules)) {
    if (!['radarr', 'sonarr'].includes(app) || !rule ||
        Object.keys(rule).sort().join(',') !== 'savePath,source,target' ||
        !/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$/.test(rule.source) ||
        !/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$/.test(rule.target) ||
        rule.target === rule.source || typeof rule.savePath !== 'string' ||
        !rule.savePath.startsWith('/') || rule.savePath.split('/').slice(1).some(v => !v || v === '.' || v === '..'))
      issue('POST_IMPORT_POLICY_RULE_INVALID');
  }
  return p;
}

async function retire(tx, app, api, policy, options = {}) {
  if (!policy?.enabled || !policy.rules[app])
    return {status: 'DISABLED'};
  const rule = policy.rules[app];
  if (!tx || tx.phase !== 'done' || tx.pinStorageVersion !== 2 ||
      !Array.isArray(tx.originals) || tx.originals.length === 0)
    issue('POST_IMPORT_REQUIRES_DONE');
  const names = tx.originals.map(t => t.hash);
  if (new Set(names).size !== names.length ||
      names.some(h => !/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(h)))
    issue('POST_IMPORT_HASH_INVALID');
  const tree = options.fs || fs;
  const pinsConfig = options.pinConfig || JSON.parse(tree.readFileSync(process.env.PIM_PIN_CONFIG || '/pim-config/pins.json', 'utf8'));
  if (!pinsConfig?.downloadsRoot || !Array.isArray(pinsConfig.stores) || !pinsConfig.stores.length)
    issue('POST_IMPORT_PIN_CONFIG_INVALID');
  const inside = (name, root) => name === root || name.startsWith(root.endsWith('/') ? root : root + '/');
  if (!inside(rule.savePath, pinsConfig.downloadsRoot))
    issue('POST_IMPORT_SAVE_PATH_OUTSIDE_DOWNLOADS');
  const items = [...(tx.items || []), ...(tx.redirects || [])];
  if (!items.length) return {status: 'SKIPPED_NO_SOURCES'};
  const pins = new Set((tx.events || []).map(e => e.pin).filter(Boolean));
  if (tx.pin) pins.add(tx.pin);
  if (!pins.size) return {status: 'SKIPPED_NO_PINS'};
  const sources = new Map();
  for (const item of items) {
    const location = item.path, pin = item.pin || tx.pin;
    if (typeof location !== 'string' || typeof pin !== 'string' ||
        !pins.has(pin) || !inside(location, pinsConfig.downloadsRoot) ||
        !pinsConfig.stores.some(store => inside(pin, store.root)))
      issue('POST_IMPORT_SOURCE_OUTSIDE_ROOTS');
    let st;
    try {
      st = tree.lstatSync(location);
      if (!st.isSymbolicLink() || tree.readlinkSync(location) !== pin ||
          !tree.statSync(pin).isFile())
        issue('POST_IMPORT_SOURCE_NOT_PIN_LINK');
    } catch {
      issue('POST_IMPORT_SOURCE_NOT_PIN_LINK');
    }
    sources.set(location, pin);
  }
  const cats = await api.call('/torrents/categories');
  if (!cats || cats[rule.target]?.savePath !== rule.savePath)
    issue('POST_IMPORT_TARGET_CATEGORY_UNAVAILABLE');
  const ts = await api.call('/torrents/info', {hashes: names.join('|')});
  if (!Array.isArray(ts) || ts.length !== names.length ||
      new Set(ts.map(t => t.hash)).size !== names.length ||
      ts.some(t => !names.includes(t.hash)))
    issue('POST_IMPORT_TORRENT_SET_CHANGED');
  const pending = ts.filter(t => t.category === rule.source);
  const excluded = ts.filter(t => ![rule.source, rule.target].includes(t.category));
  if (excluded.length && excluded.length + pending.length !== ts.length)
    issue('POST_IMPORT_PARTIAL_CATEGORY_GROUP');
  // Only single-file, fully verified source links are eligible. A directory
  // content_path means multi-file torrents: defer rather than guessing.
  for (const t of pending) {
    if (t.progress !== 1 || t.amount_left !== 0 || t.save_path !== rule.savePath ||
        typeof t.auto_tmm !== 'boolean' || !sources.has(t.content_path))
      issue('POST_IMPORT_TORRENT_PROOF_INCOMPLETE');
  }
  if (!pending.length) return {status: 'ALREADY_RETIRED_OR_UNTRACKED', skipped: excluded.length};
  if (options.dryRun) return {status: 'DRY_RUN', pending: pending.map(t => t.hash)};
  const completed = [];
  for (const t of pending) {
    const initial = {
      save_path: t.save_path, content_path: t.content_path,
      progress: t.progress, amount_left: t.amount_left
    };
    async function verify(expectedCategory, expectedManagement) {
      const items = await api.call('/torrents/info', {hashes: t.hash});
      if (items.length !== 1 || items[0].hash !== t.hash ||
          items[0].category !== expectedCategory ||
          items[0].auto_tmm !== expectedManagement ||
          Object.keys(initial).some(k => items[0][k] !== initial[k]))
        issue('POST_IMPORT_TORRENT_CHANGED');
      if (!tree.lstatSync(t.content_path).isSymbolicLink() ||
          tree.readlinkSync(t.content_path) !== sources.get(t.content_path) ||
          !tree.statSync(sources.get(t.content_path)).isFile())
        issue('POST_IMPORT_SOURCE_CHANGED');
      return items[0];
    }
    await verify(rule.source, t.auto_tmm);
    if (t.auto_tmm) {
      await api.call('/torrents/setAutoManagement', {hashes: t.hash, enable: 'false'}, true);
      await verify(rule.source, false);
    }
    await api.call('/torrents/setCategory', {hashes: t.hash, category: rule.target}, true);
    await verify(rule.target, false);
    completed.push(t.hash);
  }
  return {status: 'APPLIED', completed, skipped: excluded.length};
}

module.exports = {loadPolicy, retire};
