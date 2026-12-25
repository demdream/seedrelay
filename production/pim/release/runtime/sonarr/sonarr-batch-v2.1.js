'use strict';

const fs = require('node:fs');
const path = require('node:path');

const core = require('./active-core-v2.1');
const {withPathObservation} = require('../../shared/paths');
const durable = require('../../shared/durable');
const history = require('../../shared/sonarr-history');
const structure = require('../../shared/qbit-structure');

const {
  BASE,
  fail,
  exists,
  digest,
  json,
  log,
  normalizeEvent,
  qbit,
  verifyArr,
  ensurePin,
  groupFor,
  assertStable,
  checksum,
  originallyStopped,
  waitStopped,
  restoreStates,
  fileInfo,
  sameFile,
  torrentFilePath
} = core;

const SONARR = process.env.SONARR_WORK || '/sonarr-work';
const QUIET_MS = 30 * 1000;
const VIDEO_RE = /\.(mkv|mp4|m4v|avi|ts|m2ts)$/i;
const sleep = ms => new Promise(r => setTimeout(r, ms));

function say(msg) {
  console.log(new Date().toISOString(), msg);
}

function loadQueuedEvents(downloadId) {
  const queue = path.join(SONARR, 'queue');

  const out = [];

  for (const name of fs.readdirSync(queue)
    .filter(n => /^[A-Za-z0-9_.-]+\.import$/.test(n))
    .sort()) {

    const eventFile = path.join(queue, name);
    const initial = fs.lstatSync(eventFile);
    if (!initial.isFile() || initial.size > 1024 * 1024) fail('UNSAFE_EVENT_FILE');
    const raw = fs.readFileSync(eventFile);
    const after = fs.lstatSync(eventFile);
    if (initial.dev !== after.dev || initial.ino !== after.ino || initial.size !== after.size || initial.mtimeMs !== after.mtimeMs) fail('QUEUE_EVENT_CHANGED');
    const ev = normalizeEvent(raw.toString('utf8'));

    if (ev.app !== 'sonarr') continue;
    if ((ev.downloadId || '').toLowerCase() !== downloadId) continue;

    const st = fs.statSync(eventFile);

    out.push({
      queueName: name,
      queueHash: digest(raw),
      rawBase64: raw.toString('base64'),
      eventFile,
      mtimeMs: st.mtimeMs,
      event: ev
    });
  }

  if (!out.length) fail('NO_SONARR_EVENTS_FOR_DOWNLOAD');

  const newest = Math.max(...out.map(x => x.mtimeMs));

  if (Date.now() - newest < QUIET_MS)
    fail('SONARR_GROUP_NOT_QUIET');


  return out;
}

async function validateTorrentGroup(api, downloadId, queued) {
  const torrents = await api.snapshot();

  const main = torrents.find(
    t => t.hash.toLowerCase() === downloadId
  );

  if (!main)
    fail('MAIN_TORRENT_NOT_FOUND');

  if (
    main.progress !== 1 ||
    /checking|queuedForChecking|moving|error|missing|downloading/i.test(main.state)
  )
    fail('MAIN_TORRENT_NOT_READY');

  const media = main.files
    .filter(f => f.priority !== 0 && VIDEO_RE.test(f.name || ''))
    .map(f => torrentFilePath(main, f));

  const eventSources = new Set(queued.map(x => x.event.source));

  if (
    media.length !== eventSources.size ||
    media.some(p => !eventSources.has(p))
  )
    fail('TORRENT_MEDIA_EVENT_SET_MISMATCH');

  return {torrents, main};
}


async function waitForReadyStableSnapshot(api, entries) {
  // Fresh bounded observations, no quiet timer. The transaction still verifies
  // its structure again before each mutation and incorporates existing cross-seeds.
  const observe = async () => {
    const snapshot = await api.snapshot();
    withPathObservation(() => {
      for (const e of entries) {
        const g = groupFor(e.event.source, snapshot);
        if (g.missing || !g.group.length || g.group.some(t => t.progress !== 1 ||
            t.matched.some(f => f.progress !== 1) || /checking|queuedForChecking|moving|error|missing/i.test(t.state)))
          fail('GROUP_NOT_READY');
        assertStable(e.sourceInfo, e.event.source);
        assertStable(e.targetInfo, e.event.target);
      }
    });
    return snapshot;
  };
  const first = await observe(), second = await observe();
  if (structure.fingerprint(first) !== structure.fingerprint(second)) fail('QBIT_STRUCTURE_CHANGED');
  return second;
}


async function stopSequential(api, hashes) {
  for (let i = 0; i < hashes.length; i++) {
    const hash = hashes[i];

    say(
      `STOP SEQUENTIEL ${i + 1}/${hashes.length} : ${hash}`
    );

    let stopped = false;

    for (let attempt = 1; attempt <= 3; attempt++) {
      try {
        if (attempt > 1) {
          say(
            `STOP RETRY ${attempt}/3 : ${hash}`
          );
        }

        await api.call(
          '/torrents/stop',
          {hashes: hash},
          true
        );

        await waitStopped(api, [hash]);

        stopped = true;
        break;

      } catch (e) {
        if (e?.code !== 'QBIT_NETWORK_ERROR')
          throw e;

        say(
          `STOP NETWORK ERROR tentative ${attempt}/3 : ${hash}`
        );

        const delay = attempt === 1 ? 500 : 1500;

        say(
          `STOP RECOVERY WAIT : ${delay} ms`
        );

        await sleep(delay);

        try {
          const ts = await api.call(
            '/torrents/info',
            {hashes: hash}
          );

          const confirmed =
            ts.length === 1 &&
            /^(stopped|paused)/i.test(ts[0].state || '');

          if (confirmed) {
            say(
              `STOP CONFIRME APRES ERREUR RESEAU : ${hash}`
            );

            stopped = true;
            break;
          }

        } catch (probeError) {
          if (probeError?.code !== 'QBIT_NETWORK_ERROR')
            throw probeError;

          say(
            `STOP STATUS CHECK NETWORK ERROR : ${hash}`
          );
        }

        if (attempt === 3) {
          say(
            `STOP ABANDON APRES 3 TENTATIVES : ${hash}`
          );

          throw e;
        }
      }
    }

    if (!stopped)
      fail('STOP_NOT_CONFIRMED');
  }
}

async function recheckSequential(api, hashes) {
  for (let i = 0; i < hashes.length; i++) {
    const hash = hashes[i];

    say(
      `RECHECK SEQUENTIEL ${i + 1}/${hashes.length} : ${hash}`
    );

    await api.call(
      '/torrents/recheck',
      {hashes: hash},
      true
    );

    await core.recheck(api, [hash]);
  }
}

async function verifyAll(tx) {
  for (const e of tx.events) {
    await verifyArr(e.event);

    assertStable(e.targetInfo, e.event.target);

    if (e.protectedExisting) {
      if (!sameFile(fileInfo(e.event.source), e.targetInfo))
        fail('PROTECTED_SOURCE_CHANGED');
    }
  }
}

async function prepareBatch(api, downloadId, txFile, options = {}) {
  const queuedRaw = options.queued || loadQueuedEvents(downloadId);
  const arr = options.arr || core.arrClient('sonarr');
  const proof = await history.correlate(queuedRaw, arr);
  const queued = proof.selected;
  const verify = options.verify || (ev => core.verifyArr(ev, arr));

  const {torrents, main} =
    await validateTorrentGroup(api, downloadId, queued);

  say(
    `PREPARE ${main.name} : ${queued.length} événements`
  );

  const initialGroups = withPathObservation(() => new Map(queued.map(q => [q.event.source, groupFor(q.event.source, torrents)])));
  const entries = [];

  for (let i = 0; i < queued.length; i++) {
    const q = queued[i];
    const ev = q.event;

    say(
      `VERIFY ${i + 1}/${queued.length} ${path.basename(ev.source)}`
    );

    const metadata = await verify(ev);

    const src = fileInfo(ev.source);
    const target = fileInfo(ev.target);

    if (src.size !== target.size)
      fail('SOURCE_TARGET_SIZE_MISMATCH');

    const belongsToMain = main.files.some(
      f => torrentFilePath(main, f) === ev.source
    );

    if (!belongsToMain)
      fail('EVENT_SOURCE_NOT_IN_MAIN_TORRENT');

    if (sameFile(src, target)) {
      const protectedGroup=initialGroups.get(ev.source);
      if(protectedGroup.missing||!protectedGroup.group.length)fail('GROUP_HAS_UNREADABLE_SELECTED_FILES');
      const pin = ensurePin(ev.target, {...metadata, hashes: protectedGroup.group.map(t=>t.hash)});
      say(`  déjà protégé : ${path.basename(ev.source)}`);

      entries.push({
        queueName: q.queueName,
        queueHash: q.queueHash,
        event: ev,
        metadata,
        sourceInfo: src,
        targetInfo: target,
        protectedExisting: true,
        pin
      });

      continue;
    }

    if (src.symlink)
      fail('UNEXPECTED_SOURCE_SYMLINK');

    const initialGroup = initialGroups.get(ev.source);

    if (initialGroup.missing)
      fail('GROUP_HAS_UNREADABLE_SELECTED_FILES');

    if (
      !initialGroup.group.length ||
      initialGroup.group.some(
        t =>
          t.progress !== 1 ||
          t.matched.some(f => f.progress !== 1) ||
          /checking|queuedForChecking|moving|error|missing/i.test(t.state)
      )
    )
      fail('GROUP_NOT_READY');

    const pin = ensurePin(ev.target, {
      ...metadata,
      hashes: initialGroup.group.map(t => t.hash)
    });

    if (api.keepAlive) await api.keepAlive();
    say(`  checksum source : ${path.basename(ev.source)}`);
    const sourceHash = await checksum(ev.source);

    if (api.keepAlive) await api.keepAlive();
    say(`  checksum cible  : ${path.basename(ev.target)}`);
    const targetHash = await checksum(ev.target);

    assertStable(src, ev.source);
    assertStable(target, ev.target);

    if (sourceHash !== targetHash)
      fail('CONTENT_HASH_MISMATCH');

    entries.push({
      queueName: q.queueName,
      queueHash: q.queueHash,
      event: ev,
      metadata,
      sourceInfo: src,
      targetInfo: target,
      protectedExisting: false,
      pin,
      contentSha256: sourceHash
    });
  }

  for (const e of entries)
    await verify(e.event);

  // Snapshot final stabilisé juste avant transaction.
  // Un cross-seed apparu pendant les checksums est intégré au groupe
  // et attendu au lieu de provoquer un échec immédiat.
  const fresh = await (options.stableSnapshot || waitForReadyStableSnapshot)(api, entries);

  const originals = new Map();
  const items = [];
  const redirects = new Map();
  const usedPaths = new Set();

  const finalGroups = withPathObservation(() => new Map(entries.map(e => [e.event.source, groupFor(e.event.source, fresh)])));
  for (let i = 0; i < entries.length; i++) {
    const e = entries[i];

    const g = finalGroups.get(e.event.source);

    if (g.missing)
      fail('GROUP_CHANGED_WITH_MISSING_FILES');

    if (
      !g.group.length ||
      g.group.some(
        t =>
          t.progress !== 1 ||
          t.matched.some(f => f.progress !== 1) ||
          /checking|queuedForChecking|moving|error|missing/i.test(t.state)
      )
    )
      fail('GROUP_CHANGED_OR_NOT_READY');

    for (const t of g.group) {
      if (!originals.has(t.hash)) {
        originals.set(t.hash, {
          hash: t.hash,
          state: t.state,
          force_start: t.force_start || false
        });
      }
    }

    if (e.protectedExisting) {
      for (const t of g.group) for (const f of t.matched) {
        if (!fs.lstatSync(f.path).isSymbolicLink() || fs.readlinkSync(f.path)===e.pin) continue;
        const old=redirects.get(f.path);
        if(old&&old.pin!==e.pin)fail('REDIRECT_USED_BY_MULTIPLE_EVENTS');
        redirects.set(f.path,{path:f.path,raw:fs.readlinkSync(f.path),pin:e.pin,targetInfo:e.targetInfo});
      }
      continue;
    }

    if (!g.physical.length)
      fail('NO_PHYSICAL_SOURCE');

    for (const p of g.physical) {
      if (usedPaths.has(p))
        fail('PHYSICAL_PATH_USED_BY_MULTIPLE_EVENTS');

      usedPaths.add(p);

      const info = fileInfo(p);

      if (!sameFile(info, e.sourceInfo))
        fail('PHYSICAL_SOURCE_IDENTITY_CHANGED');

      const backup =
        p +
        '.pim-batch-' +
        digest(txFile + '|' + p).slice(0, 16) +
        '.backup';

      if (exists(backup))
        fail('BACKUP_PATH_COLLISION');

      items.push({
        eventIndex: i,
        path: p,
        backup,
        pin: e.pin,
        sourceInfo: e.sourceInfo,
        targetInfo: e.targetInfo
      });
    }
  }

  if (!originals.size)
    fail('NO_TORRENTS_IN_TRANSACTION');

  const tx = {
    schemaVersion: 3,
    pinStorageVersion: 2,
    qbitStructure: structure.fingerprint(fresh),
    queueEvidence: proof.evidence,
    correlationProof: proof,
    kind: 'sonarr-download-batch',
    phase: 'prepared',
    downloadId,
    preparedAt: new Date().toISOString(),
    events: entries,
    redirects: [...redirects.values()],
    originals: [...originals.values()],
    items
  };

  await history.revalidate(proof, arr);
  for (const e of entries) core.validateIsolatedPin(e.pin, e.targetInfo, BASE);
  json(txFile, tx);

  say(
    `PREPARED : ${entries.length} épisodes, ` +
    `${items.length} sources physiques, ` +
    `${originals.size} torrent(s)`
  );

  return tx;
}

async function finishBatch(tx, txFile, api, options = {}) {
  if (tx.pinStorageVersion !== 2) fail('LEGACY_TRANSACTION_REQUIRES_REVIEW');
  const arr = options.arr || core.arrClient('sonarr');
  if (tx.phase !== 'done') await structure.assertStructure(tx,api);
  await history.revalidate(tx.correlationProof, arr);
  for (const e of tx.events) core.validateIsolatedPin(e.pin, e.targetInfo, BASE);
  const verify = options.verifyAll || verifyAll;
  const hashes = tx.originals.map(t => t.hash);
  const persist = () => json(txFile, tx);

  if (!['done', 'rolled-back'].includes(tx.phase)) {
    say(`STOP SEQUENTIEL : ${hashes.length} torrent(s)`);

    await stopSequential(api, hashes);
  }

  if (tx.phase === 'prepared') {
    await history.revalidate(tx.correlationProof, arr);
    await verify(tx);

    await structure.assertStructure(tx,api);
    for (const r of tx.redirects || []) {
      if (fs.readlinkSync(r.path)!==r.pin) {
        if(fs.readlinkSync(r.path)!==r.raw)fail('REDIRECT_SOURCE_CHANGED');
        assertStable(r.targetInfo,r.path);
        const tmp=r.path+'.pim-redirect-'+digest(txFile).slice(0,16);
        if(exists(tmp)){if(!fs.lstatSync(tmp).isSymbolicLink()||fs.readlinkSync(tmp)!==r.pin)fail('TEMPORARY_LINK_COLLISION');}
        else durable.symlink(r.pin,tmp);
        durable.rename(tmp,r.path);
      }
      assertStable(r.targetInfo,r.path);
    }
    for (const item of tx.items) {
      if (!exists(item.backup)) {
        assertStable(item.sourceInfo, item.path);
        durable.rename(item.path, item.backup);
      } else {
        assertStable(item.sourceInfo, item.backup);
      }

      if (!exists(item.path))
        durable.symlink(item.pin, item.path);

      if (
        !fs.lstatSync(item.path).isSymbolicLink() ||
        !sameFile(fileInfo(item.path), item.targetInfo)
      )
        fail('SWITCHED_SOURCE_INVALID');
    }

    tx.phase = 'switched';
    tx.switchedAt = new Date().toISOString();
    persist();

    say(`SWITCHED : ${tx.items.length} source(s)`);
  }

  if (tx.phase === 'switched') {
    for (const item of tx.items) {
      assertStable(item.sourceInfo, item.backup);

      if (!sameFile(fileInfo(item.path), item.targetInfo))
        fail('SWITCHED_SOURCE_INVALID');
    }

    say(`RECHECK SEQUENTIEL : ${hashes.length} torrent(s)`);

    await (options.recheck || recheckSequential)(api, hashes);

    await history.revalidate(tx.correlationProof, arr);
    await verify(tx);

    for (const item of tx.items) {
      if (!sameFile(fileInfo(item.path), item.targetInfo))
        fail('POST_RECHECK_SOURCE_INVALID');
    }

    tx.phase = 'verified';
    tx.verifiedAt = new Date().toISOString();
    persist();

    say('RECHECK OK');
  }

  if (tx.phase === 'verified' || tx.phase === 'resumed') {
    await restoreStates(api, tx.originals);

    let after, resumed = false;
    for (let attempt = 0; attempt < 30; attempt++) {
      after = await api.call('/torrents/info', {hashes: hashes.join('|')});
      resumed = after.length === hashes.length && after.every(t => t.progress === 1 &&
        !/checking|queuedForChecking|error|missing/i.test(t.state) &&
        originallyStopped(t) === originallyStopped(tx.originals.find(o => o.hash === t.hash) || {}));
      if (resumed) break;
      await sleep(options.resumeDelay ?? 100);
    }
    if (!resumed) fail('POST_RESUME_INVALID');

    tx.phase = 'resumed';
    tx.resumedAt =
      tx.resumedAt || new Date().toISOString();

    persist();

    await history.revalidate(tx.correlationProof, arr);
    await verify(tx);

    await structure.assertStructure(tx,api);
    for(const r of tx.redirects||[]){if(fs.readlinkSync(r.path)!==r.pin)fail('REDIRECT_SOURCE_CHANGED');assertStable(r.targetInfo,r.path);}
    for (const item of tx.items) {
      core.validateIsolatedPin(item.pin,item.targetInfo,BASE);
      if (!sameFile(fileInfo(item.path), item.targetInfo))
        fail('FINAL_SOURCE_INVALID');

      if (exists(item.backup)) {
        assertStable(item.sourceInfo, item.backup);
        durable.unlink(item.backup);
      }
    }

    tx.phase = 'done';
    tx.completedAt = new Date().toISOString();
    tx.backupsRemoved = tx.items.length;

    persist();

    say(
      `DONE : ${tx.events.length} événements, ` +
      `${tx.items.length} backup(s) supprimé(s)`
    );
  }

  return tx;
}

async function rollbackBatch(tx, txFile, api, options = {}) {
  if (tx.pinStorageVersion !== 2) fail('LEGACY_TRANSACTION_REQUIRES_REVIEW');
  const hashes = tx.originals.map(t => t.hash);

  say('ROLLBACK');

  say(`STOP ROLLBACK SEQUENTIEL : ${hashes.length} torrent(s)`);

  await stopSequential(api, hashes);

  for (const item of [...tx.items].reverse()) {
    if (exists(item.backup)) {
      assertStable(item.sourceInfo, item.backup);

      if (exists(item.path)) {
        if (
          !fs.lstatSync(item.path).isSymbolicLink() ||
          !sameFile(fileInfo(item.path), item.targetInfo)
        )
          fail('ROLLBACK_PATH_CHANGED');

        durable.unlink(item.path);
      }

      durable.rename(item.backup, item.path);
    } else {
      assertStable(item.sourceInfo, item.path);
    }
  }

  for (const r of [...(tx.redirects||[])].reverse()) {
    const raw=fs.readlinkSync(r.path);
    if(raw===r.raw){assertStable(r.targetInfo,r.path);continue;}
    if(raw!==r.pin)fail('REDIRECT_ROLLBACK_SOURCE_CHANGED');
    const old=path.posix.isAbsolute(r.raw)?r.raw:path.posix.resolve(path.posix.dirname(r.path),r.raw);
    assertStable(r.targetInfo,old); // Never restore a link to a now-missing media.
    const tmp=r.path+'.pim-redirect-rollback-'+digest(txFile).slice(0,16);
    if(exists(tmp))fail('TEMPORARY_LINK_COLLISION');
    durable.symlink(r.raw,tmp);durable.rename(tmp,r.path);assertStable(r.targetInfo,r.path);
  }

  say('RECHECK ROLLBACK SEQUENTIEL');

  await (options.recheck || recheckSequential)(api, hashes);

  await restoreStates(api, tx.originals);

  tx.phase = 'rolled-back';
  tx.rolledBackAt = new Date().toISOString();

  json(txFile, tx);

  say('ROLLBACK OK');
}

function archiveCompleted(tx) {
  if (tx.phase !== 'done') fail('ARCHIVE_REQUIRES_DONE');
  const archiveDir =
    path.join(SONARR, 'processed', 'active-v2');

  fs.mkdirSync(archiveDir, {
    recursive: true,
    mode: 0o770
  });

  let count = 0;

  for (const e of tx.queueEvidence || tx.events) {
    const src =
      path.join(SONARR, 'queue', e.queueName);

    const dst =
      path.join(
        archiveDir,
        e.queueName +
        '.' +
        e.queueHash.slice(0, 16) +
        '.import'
      );

    if (!exists(src)) {
      if (!exists(dst) || digest(fs.readFileSync(dst)) !== e.queueHash) fail('ARCHIVE_EVIDENCE_MISSING');
      continue;
    }
    if (digest(fs.readFileSync(src)) !== e.queueHash) fail('QUEUE_EVENT_CHANGED');
    const bytes=Buffer.from(e.rawBase64,'base64');
    if (digest(bytes)!==e.queueHash) fail('JOURNAL_EVENT_CORRUPT');
    if (!exists(dst)) {
      const fd=fs.openSync(dst,'wx',0o660);
      try {fs.writeFileSync(fd,bytes);fs.fsyncSync(fd);} finally {fs.closeSync(fd);}
      durable.syncDir(archiveDir);
    } else if (digest(fs.readFileSync(dst))!==e.queueHash) fail('ARCHIVE_COLLISION');
    if (digest(fs.readFileSync(src))!==e.queueHash) fail('QUEUE_EVENT_CHANGED');
    durable.unlink(src);
    count++;
  }

  say(`ARCHIVE : ${count} événement(s)`);
}

module.exports = {loadQueuedEvents, validateTorrentGroup, prepareBatch, finishBatch, rollbackBatch, archiveCompleted, waitForReadyStableSnapshot};
