'use strict';
const fs = require('node:fs');
const durable = require('../../shared/durable');
const structure = require('../../shared/qbit-structure');
const {unrelatedMissingLegacyPin} = require('../../shared/missing-reference');
const path = require('node:path');
const crypto = require('node:crypto');
const {fileInfo, sameFile, mapUnder, torrentFilePath} = require('./paths');
const {ensureIsolatedPin, validateIsolatedPin, config: pinConfig, inside: insidePinRoot} = require('./pin-policy');
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const BASE = process.env.MIGRATOR_BASE || '/work';
const MEDIA = []; // Legacy export retained; mappings must be explicit in pins.json.

function fail(code) { const e = new Error(code); e.code = code; throw e; }
function exists(p) { try { fs.lstatSync(p); return true; } catch (e) { if(e.code === 'ENOENT') return false; throw e; } }
function digest(value) { return crypto.createHash('sha256').update(value).digest('hex'); }
function json(file, value) { durable.json(file, value); }

function log(entry) {
  const file = path.join(BASE, 'logs', 'active-' + new Date().toISOString().slice(0, 10) + '.jsonl');
  fs.mkdirSync(path.dirname(file), {recursive: true});
  fs.appendFileSync(file, JSON.stringify({time: new Date().toISOString(), ...entry}) + '\n', {mode: 0o660});
  console.log(JSON.stringify(entry));
}
function mapMedia(value) {
  const mapping = (pinConfig().arrMappings || []).find(([arr]) => value?.startsWith(arr + '/'));
  if (!mapping) fail('UNMAPPED_MEDIA_PATH');
  return mapUnder(value, ...mapping);
}
function normalizeEvent(text) {
  const ev = Object.create(null);
  for (const line of text.split('\n')) {
    if (!/^(radarr|sonarr)_/.test(line)) continue;
    const at = line.indexOf('=');
    if (at < 0 || Object.hasOwn(ev, line.slice(0, at))) fail('MALFORMED_EVENT');
    ev[line.slice(0, at)] = line.slice(at + 1).replace(/\r$/, '');
  }
  const app = ev.radarr_eventtype ? 'radarr' : 'sonarr';
  if (!['Download', 'Upgrade'].includes(ev[app + '_eventtype'])) fail('NOT_AN_IMPORT_EVENT');
  const isMovie = app === 'radarr';
  const prefix = app + (isMovie ? '_moviefile_' : '_episodefile_');
  const entityId = ev[app + (isMovie ? '_movie_id' : '_series_id')];
  const fileId = ev[prefix + 'id'];
  if (!/^\d+$/.test(entityId || '') || (fileId && !/^\d+$/.test(fileId))) fail('INVALID_ARR_IDS');
  if (!isMovie && !fileId) fail('SONARR_REQUIRES_PER_FILE_EVENT');
  return {app, entityId: Number(entityId), fileId: fileId ? Number(fileId) : null,
    title: ev[app + (isMovie ? '_movie_title' : '_series_title')] || '',
    downloadId: ev[app + '_download_id'] || '', arrPath: ev[prefix + 'path'],
    source: mapUnder(ev[prefix + 'sourcepath'], '/downloads', pinConfig().downloadsRoot),
    target: mapMedia(ev[prefix + 'path'])};
}
async function qbit() { return require('../../shared/qbit-client').connect(); }

function arrClient(app) {
  const conn = pinConfig().arrConnections?.[app];
  const key = conn?.secretFile ? fs.readFileSync(conn.secretFile, 'utf8').trim() :
    fs.readFileSync('/arr/' + app + '/config.xml', 'utf8').match(/<ApiKey>([^<]+)<\/ApiKey>/)?.[1];
  if (!key) fail('ARR_KEY_UNAVAILABLE');
  const base = pinConfig().arrConnections?.[app]?.base;
  if (!base || !/^https?:\/\//.test(base)) fail('ARR_BASE_REQUIRED');
  return async (endpoint, params = {}) => {
    let r;
    try { r = await fetch(base + '/api/v3/' + endpoint + '?' + new URLSearchParams(params),
      {headers: {'X-Api-Key': key}, redirect: 'error', signal: AbortSignal.timeout(15000)}); }
    catch { fail('ARR_NETWORK_ERROR'); }
    if (!r.ok) fail('ARR_HTTP_' + r.status);
    return r.json();
  };
}
async function verifyArr(event, api = arrClient(event.app)) {
  let f, episodeIds = [];
  if (event.app === 'radarr') {
    const movie = await api('movie/' + event.entityId);
    if (!movie.hasFile || !movie.movieFile) fail('NO_CURRENT_MOVIE_FILE');
    f = movie.movieFile;
    const current = f.path || path.posix.join(movie.path, f.relativePath);
    if (mapMedia(current) !== event.target) fail('ARR_TARGET_SUPERSEDED');
  } else {
    f = await api('episodefile/' + event.fileId);
    if (f.seriesId !== event.entityId || mapMedia(f.path) !== event.target) fail('ARR_TARGET_SUPERSEDED');
    const episodes = await api('episode', {seriesId: event.entityId});
    episodeIds = episodes.filter(e => e.hasFile && e.episodeFileId === f.id).map(e => e.id);
    if (!episodeIds.length) fail('EPISODE_FILE_NOT_CURRENT');
  }
  if (event.fileId && f.id !== event.fileId) fail('ARR_FILE_ID_SUPERSEDED');
  const info = fileInfo(event.target);
  if (BigInt(f.size) !== BigInt(info.size)) fail('ARR_SIZE_MISMATCH');
  return {app: event.app, entityId: event.entityId, fileId: f.id, episodeIds, originalMediaPath: event.target};
}
function ensurePin(target, metadata) {
  return ensureIsolatedPin(target, metadata, {BASE, fileInfo, sameFile, digest, json, exists});
}

function groupFor(source, torrents) {
  const info = fileInfo(source);
  const group = [];
  const physical = new Set();
  let missing = 0;
  const missingLegacyIncidents = [];
  for (const t of torrents) {
    const matched = [];
    for (const f of t.files) {
      let p;
      try {
        p = torrentFilePath(t, f);
        const resolved = fileInfo(p);
        if (sameFile(resolved, info)) {
          matched.push({path: p, index: f.index, progress: f.progress, identity: resolved});
          if (insidePinRoot(resolved.realpath, pinConfig().downloadsRoot) && fs.lstatSync(resolved.realpath).isFile()) physical.add(resolved.realpath);
        }
      } catch (e) {
        // Only selected files can participate in the data graph.
        if (f.priority !== 0 && t.progress === 1) {
          if (e.code === 'ENOENT' && p && unrelatedMissingLegacyPin(p, info)) missingLegacyIncidents.push({hash: t.hash, path: p, incident: 'LEGACY_PIN_MISSING'});
          else if (e.code === 'ENOENT' && p && Number.isSafeInteger(f.size) && f.size >= 0 && BigInt(f.size) !== BigInt(info.size))
            log({status: 'unrelated-missing-download', hash: t.hash, path: p});
          else missing++;
        }
      }
    }
    if (matched.length) group.push({...t, matched});
  }
  return {group, physical: [...physical], missing, missingLegacyIncidents};
}
function assertStable(info, p) {
  const now = fileInfo(p);
  if (!sameFile(info, now) || now.size !== info.size || now.mtimeNs !== info.mtimeNs) fail('FILE_CHANGED_DURING_TRANSACTION');
}
async function checksum(p) {
  const hash = crypto.createHash('sha256');
  for await (const chunk of fs.createReadStream(p, {highWaterMark: 4 * 1024 * 1024})) hash.update(chunk);
  return hash.digest('hex');
}
function originallyStopped(t) { return /^(stopped|paused)/i.test(t.state); }
async function waitStopped(api, hashes) {
  for (let n = 0; n < 60; n++) {
    const ts = await api.call('/torrents/info', {hashes: hashes.join('|')});
    if (ts.length === hashes.length && ts.every(originallyStopped)) return;
    await sleep(500);
  }
  fail('STOP_TIMEOUT');
}

async function stopSequential(api, hashes) {
  for (let i = 0; i < hashes.length; i++) {
    const hash = hashes[i];
    let stopped = false;

    for (let attempt = 1; attempt <= 3; attempt++) {
      try {
        await api.call('/torrents/stop', {hashes: hash}, true);
        await waitStopped(api, [hash]);
        stopped = true;
        break;
      } catch (e) {
        if (e?.code !== 'QBIT_NETWORK_ERROR') throw e;

        log({
          status: 'stop-network-error',
          hash,
          attempt,
          maxAttempts: 3
        });

        const delay = attempt === 1 ? 500 : 1500;
        await sleep(delay);

        try {
          const ts = await api.call('/torrents/info', {hashes: hash});
          const confirmed =
            ts.length === 1 &&
            /^(stopped|paused)/i.test(ts[0].state || '');

          if (confirmed) {
            log({
              status: 'stop-confirmed-after-network-error',
              hash,
              attempt
            });
            stopped = true;
            break;
          }
        } catch (probeError) {
          if (probeError?.code !== 'QBIT_NETWORK_ERROR') throw probeError;

          log({
            status: 'stop-status-check-network-error',
            hash,
            attempt
          });
        }

        if (attempt === 3) {
          log({
            status: 'stop-abandon-after-retries',
            hash,
            attempts: 3
          });
          throw e;
        }
      }
    }

    if (!stopped) fail('STOP_NOT_CONFIRMED');
  }
}

const {recheck} = require('../../shared/recheck');
async function restoreStates(api, originals) {
  const keepStopped = originals.filter(originallyStopped).map(t => t.hash);
  if (keepStopped.length) await stopSequential(api, keepStopped);
  const resume = originals.filter(t => !originallyStopped(t)).map(t => t.hash);
  if (resume.length) await api.call('/torrents/start', {hashes: resume.join('|')}, true);
  const force = originals.filter(t => t.force_start && !originallyStopped(t)).map(t => t.hash);
  if (force.length) await api.call('/torrents/setForceStart', {hashes: force.join('|'), value: 'true'}, true);
}
async function finishTransaction(tx, txFile, api, verify = verifyArr, options = {}) {
  if (tx.pinStorageVersion !== 2) fail('LEGACY_TRANSACTION_REQUIRES_REVIEW');
  validateIsolatedPin(tx.pin, tx.targetInfo, BASE);
  if (tx.phase !== 'done') await structure.assertStructure(tx, api);
  const hashes = tx.originals.map(t => t.hash);
  const persist = () => json(txFile, tx);
  // Crash recovery always starts by stopping the affected group and preserving backups.
  if (!['done', 'rolled-back'].includes(tx.phase)) {
    await stopSequential(api, hashes);
  }
  if (tx.phase === 'prepared') {
    await verify(tx.event);
    assertStable(tx.targetInfo, tx.target);
    validateIsolatedPin(tx.pin, tx.targetInfo, BASE);
    await structure.assertStructure(tx, api);
    for (const item of tx.items) {
      if (!exists(item.backup)) { assertStable(tx.sourceInfo, item.path); durable.rename(item.path, item.backup); }
      else assertStable(tx.sourceInfo, item.backup);
      if (!exists(item.path)) durable.symlink(tx.pin, item.path);
      if (!sameFile(fileInfo(item.path), tx.targetInfo)) fail('SWITCHED_SOURCE_INVALID');
    }
    tx.phase = 'switched'; persist();
  }
  if (tx.phase === 'switched') {
    for (const item of tx.items) {
      assertStable(tx.sourceInfo, item.backup);
      if (!sameFile(fileInfo(item.path), tx.targetInfo)) fail('SWITCHED_SOURCE_INVALID');
    }
    await api.call('/torrents/recheck', {hashes: hashes.join('|')}, true);
    await recheck(api, hashes, options.recheckTimeout);
    await verify(tx.event);
    assertStable(tx.targetInfo, tx.pin);
    tx.phase = 'verified'; persist();
  }
  if (tx.phase === 'verified' || tx.phase === 'resumed') {
    await restoreStates(api, tx.originals);
    const after = await api.call('/torrents/info', {hashes: hashes.join('|')});
    if (after.length !== hashes.length || after.some(t => t.progress !== 1 || /checking|error|missing/i.test(t.state))) fail('POST_RESUME_INVALID');
    tx.phase = 'resumed'; persist();
    assertStable(tx.targetInfo, tx.pin);
    tx.duplicateBytesRemoved = tx.duplicateBytesRemoved ??
      (tx.items.every(item => exists(item.backup)) && Number(fs.statSync(tx.items[0].backup).nlink) === tx.items.length ? tx.sourceInfo.size : '0');
    persist();
    validateIsolatedPin(tx.pin, tx.targetInfo, BASE);
    await structure.assertStructure(tx, api);
    for (const item of tx.items) {
      if (exists(item.backup)) { assertStable(tx.sourceInfo, item.backup); durable.unlink(item.backup); }
    }
    tx.phase = 'done'; tx.completedAt = new Date().toISOString(); persist();
    log({status: 'migration-done', app: tx.event.app, title: tx.event.title, source: tx.event.source,
      target: tx.target, pin: tx.pin, torrents: hashes.length, duplicateBytesRemoved: tx.duplicateBytesRemoved});
  }
  return tx;
}
async function rollback(tx, txFile, api, options = {}) {
  if (tx.pinStorageVersion !== 2) fail('LEGACY_TRANSACTION_REQUIRES_REVIEW');
  const hashes = tx.originals.map(t => t.hash);
  await stopSequential(api, hashes);
  for (const item of tx.items) {
    if (exists(item.backup)) {
      assertStable(tx.sourceInfo, item.backup);
      if (exists(item.path)) {
        if (!fs.lstatSync(item.path).isSymbolicLink() || !sameFile(fileInfo(item.path), tx.targetInfo)) fail('ROLLBACK_PATH_CHANGED');
        durable.unlink(item.path);
      }
      durable.rename(item.backup, item.path);
    } else assertStable(tx.sourceInfo, item.path);
  }
  await api.call('/torrents/recheck', {hashes: hashes.join('|')}, true);
  await recheck(api, hashes, options.recheckTimeout);
  await restoreStates(api, tx.originals);
  tx.phase = 'rolled-back'; tx.rolledBackAt = new Date().toISOString(); json(txFile, tx);
}
async function migrate(event, api, txFile, verify = verifyArr, options = {}) {
  if (event.app !== 'radarr') fail('PROTOTYPE_RADARR_ONLY');
  const metadata = await verify(event);
  const src = fileInfo(event.source), target = fileInfo(event.target);
  if (src.size !== target.size) fail('SOURCE_TARGET_SIZE_MISMATCH');
  const torrents = await api.snapshot();
  const owners = torrents.filter(t => t.files.some(f => torrentFilePath(t, f) === event.source));
  const byId = /^[a-f0-9]{40,64}$/i.test(event.downloadId);
  const chosen = byId ? owners.filter(t => t.hash.toLowerCase() === event.downloadId.toLowerCase()) : owners;
  if (chosen.length !== 1) fail('SOURCE_TORRENT_NOT_UNIQUE_OR_HASH_MISMATCH');
  const {group, physical, missing} = groupFor(event.source, torrents);
  if (missing) fail('GROUP_HAS_UNREADABLE_SELECTED_FILES');
  if (!group.length || group.some(t => t.progress !== 1 || t.matched.some(f => f.progress !== 1) || /checking|error|missing|moving/i.test(t.state))) fail('GROUP_NOT_READY');
  const pin = ensurePin(event.target, {...metadata, hashes: group.map(t => t.hash)});
  if (sameFile(src, target)) {
    // Exact inode identity allows an atomic redirect without interrupting reads or seed.
    let redirected = 0;
    for (const t of group) for (const f of t.matched) {
      if (!fs.lstatSync(f.path).isSymbolicLink() || fs.readlinkSync(f.path) === pin) continue;
      assertStable(src, f.path);
      const temporary = f.path + '.pim-link-' + process.pid;
      if (exists(temporary)) fail('TEMPORARY_LINK_COLLISION');
      durable.symlink(pin, temporary); durable.rename(temporary, f.path); redirected++;
    }
    const result = {pinStorageVersion: 2, phase: 'done', kind: 'protected-existing', event, pin, groupHashes: group.map(t => t.hash),
      completedAt: new Date().toISOString(), redirected, duplicateBytesRemoved: '0'};
    json(txFile, result); log({status: 'existing-protected', app: event.app, title: event.title, redirected, torrents: group.length});
    return result;
  }
  if (src.symlink || !physical.length || physical.some(p => !insidePinRoot(p, pinConfig().downloadsRoot))) fail('UNSAFE_PHYSICAL_SOURCE');
  log({status: 'comparing-content', app: event.app, title: event.title, bytes: src.size});
  const sourceHash = await checksum(event.source), targetHash = await checksum(event.target);
  assertStable(src, event.source); assertStable(target, event.target);
  if (sourceHash !== targetHash) fail('CONTENT_HASH_MISMATCH');
  await verify(event);
  // Re-scan immediately before stop so newly added cross-seeds enter the transaction.
  const freshSnapshot = await api.snapshot();
  const fresh = groupFor(event.source, freshSnapshot);
  if (fresh.missing || fresh.group.some(t => t.progress !== 1 || /checking|moving|error|missing/i.test(t.state))) fail('GROUP_CHANGED_OR_NOT_READY');
  validateIsolatedPin(pin, target, BASE);
  const tx = {schemaVersion: 1, pinStorageVersion: 2, qbitStructure: structure.fingerprint(freshSnapshot), phase: 'prepared', event, target: event.target, pin, sourceInfo: src,
    targetInfo: target, contentSha256: sourceHash, preparedAt: new Date().toISOString(),
    originals: fresh.group.map(t => ({hash: t.hash, state: t.state, force_start: t.force_start || false})),
    items: fresh.physical.map(p => ({path: p, backup: p + '.pim-' + digest(txFile).slice(0, 16) + '.backup'}))};
  if (!tx.items.length || tx.items.some(x => exists(x.backup))) fail('BACKUP_PATH_COLLISION');
  json(txFile, tx);
  try { return await finishTransaction(tx, txFile, api, verify, options); }
  catch (e) {
    log({status: 'migration-error', errorCode: e.code || 'UNEXPECTED', transaction: path.basename(txFile)});
    if (['resumed', 'done'].includes(tx.phase)) throw e; // Verified data: recover by rolling forward.
    try { await rollback(tx, txFile, api, options); }
    catch (r) { tx.phase = 'manual-recovery-required'; tx.errorCode = r.code || 'UNEXPECTED'; json(txFile, tx); fail('ROLLBACK_NEEDS_ATTENTION'); }
    throw e;
  }
}
module.exports = {BASE, MEDIA, fail, exists, digest, json, log, normalizeEvent, qbit, arrClient,
  verifyArr, ensurePin, validateIsolatedPin, groupFor, assertStable, checksum, originallyStopped, waitStopped,
  recheck, restoreStates, migrate, finishTransaction, rollback, mapMedia, fileInfo, sameFile, torrentFilePath};
