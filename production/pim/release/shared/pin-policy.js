'use strict';

const fs = require('node:fs');
const path = require('node:path');
const durable = require('./durable');
const {execFileSync} = require('node:child_process');

function fail(code) { const e = new Error(code); e.code = code; throw e; }
function inside(p, root) { return p === root || p.startsWith(root + '/'); }
function absolute(p) {
  if (typeof p !== 'string' || !path.posix.isAbsolute(p) || p === '/' ||
      /[\x00-\x1f]/.test(p) || p.split('/').slice(1).some(x => !x || x === '.' || x === '..'))
    fail('PIN_INVALID_PATH');
  return p;
}
function realDirectory(p) {
  absolute(p);
  if (fs.realpathSync(p) !== p || !fs.lstatSync(p).isDirectory()) fail('PIN_DIRECTORY_ALIAS');
  return fs.statSync(p, {bigint: true});
}
function signature(s) { return [s.dev, s.ino, s.size, s.mtimeNs].map(String).join(':'); }
function identity(p) {
  const s = fs.lstatSync(p, {bigint: true});
  if (!s.isFile()) fail('PIN_NOT_REGULAR');
  return s;
}
function mountFor(p, text) {
  const entries=text.trim().split('\n').map(line=>line.split(' ')).filter(parts=>parts.length>5)
    .map(parts=>({id:parts[0],root:parts[4].replace(/\\([0-7]{3})/g,(_,v)=>String.fromCharCode(parseInt(v,8)))}))
    .filter(m=>m.root==='/'||inside(p,m.root)).sort((a,b)=>b.root.length-a.root.length);
  if(!entries.length)fail('PIN_NATIVE_MOUNT_UNKNOWN');return entries[0].id;
}
function sameNativeMount(source,destinationParent) {
  if(process.platform==='linux') {
    const text=fs.readFileSync('/proc/self/mountinfo','utf8');
    if(mountFor(source,text)!==mountFor(destinationParent,text))fail('PIN_NATIVE_MOUNT_MISMATCH');
  }
}
let configObservation = null;
function config() {
  if (configObservation) return configObservation.value;
  return readConfig();
}
function withConfigObservation(fn) {
  if (configObservation) return fn();
  const filename = process.env.PIM_PIN_CONFIG;
  const before = fs.readFileSync(filename);
  const value = readConfig();
  configObservation = {value};
  try {
    const result = fn();
    if (result && typeof result.then === "function") fail("ASYNC_PATH_OBSERVATION_FORBIDDEN");
    if (!fs.readFileSync(filename).equals(before)) fail("PIN_CONFIG_CHANGED");
    return result;
  } finally { configObservation = null; }
}
function readConfig() {
  const filename = process.env.PIM_PIN_CONFIG;
  if (!filename) fail('PIN_CONFIG_REQUIRED');
  absolute(filename);
  if (!fs.lstatSync(filename).isFile() || fs.lstatSync(filename).size > 65536) fail('PIN_INVALID_CONFIG');
  const c = JSON.parse(fs.readFileSync(filename, 'utf8'));
  if (c.schemaVersion !== 1 || !Array.isArray(c.mediaRoots) || !c.mediaRoots.length ||
      !Array.isArray(c.stores) || !c.stores.length ||
      (!c.mountContract && (!c.probe || !Array.isArray(c.probe.argv) || !c.probe.argv.length))) fail('PIN_INVALID_CONFIG');
  absolute(c.downloadsRoot);
  for (const root of c.mediaRoots) absolute(root);
  for (const s of c.stores) {
    absolute(s.root); absolute(s.mediaRoot);
    if (!c.mediaRoots.includes(s.mediaRoot) || !Array.isArray(s.backends) || !s.backends.length)
      fail('PIN_INVALID_STORE');
    for (const forbidden of [...c.mediaRoots, c.downloadsRoot])
      if (inside(s.root, forbidden) || inside(forbidden, s.root)) fail('PIN_ROOT_OVERLAP');
    absolute(s.hostRoot);
    for (const b of s.backends) {
      absolute(b.mediaRoot); absolute(b.pinRoot); absolute(b.hostPinRoot);
      if (inside(b.mediaRoot, b.pinRoot) || inside(b.pinRoot, b.mediaRoot)) fail('PIN_BACKEND_ROOT_OVERLAP');
    }
  }
  if (c.mountContract) {
    if (c.mountContract.version !== 1 || c.mountContract.arrCannotAccessPinDirectories !== true ||
        c.mountContract.qbitPinsReadOnlyAtSamePaths !== true || c.mountContract.completeReferenceRoots !== true)
      fail('PIN_MOUNT_CONTRACT_REQUIRED');
  } else {
    absolute(c.probe.argv[0]);
    if (!c.probe.argv.every(x => typeof x === 'string' && !x.includes('\0'))) fail('PIN_INVALID_PROBE');
  }
  return c;
}

function validateIsolatedPin(pin, expected, base) {
  const c = config();
  absolute(pin);
  const stores = c.stores.filter(s => path.posix.dirname(pin) === s.root);
  if (stores.length !== 1 || !/^\.pim-seed-[a-f0-9]{24}\.keep$/.test(path.posix.basename(pin)))
    fail('PIN_STORE_NOT_UNIQUE');
  const s = identity(pin);
  if (String(s.dev) !== expected.device || String(s.ino) !== expected.inode ||
      String(s.size) !== expected.size || String(s.mtimeNs) !== expected.mtimeNs)
    fail('PIN_IDENTITY_MISMATCH');
  const id = path.posix.basename(pin).slice('.pim-seed-'.length, -'.keep'.length);
  const guard = JSON.parse(fs.readFileSync(path.join(base, 'state/guards', id + '.json'), 'utf8'));
  if (guard.pin !== pin || guard.status !== 'ready' || guard.storageVersion !== 2)
    fail('PIN_GUARD_MISMATCH');
  const natives = [];
  for (const b of stores[0].backends) {
    const p = path.posix.join(b.pinRoot, path.posix.basename(pin));
    try { natives.push({path: p, stat: identity(p)}); }
    catch (e) { if (e.code !== 'ENOENT') throw e; }
  }
  if (natives.length !== 1 || natives[0].path !== guard.nativePin ||
      signature(natives[0].stat) !== guard.nativeIdentity) fail('PIN_NATIVE_IDENTITY_MISMATCH');
  realDirectory(stores[0].root);
  probe(c, stores[0], stores[0].root, 'directory');
  probe(c, stores[0], pin, 'file');
  const after = identity(pin);
  if (signature(after) !== signature(s)) fail('PIN_CHANGED_AFTER_PROBE');
}
function probe(c, store, p, kind) {
  if (c.mountContract) {
    // Administrative assertion, NOT evidence from a foreign namespace.
    if (!inside(p, store.root) || fs.realpathSync(p) !== p) fail('PIN_LOCAL_PATH_INVALID');
    const st = fs.lstatSync(p);
    if (!(kind === 'directory' ? st.isDirectory() : st.isFile())) fail('PIN_LOCAL_TYPE_INVALID');
    fs.accessSync(p, fs.constants.R_OK | (kind === 'directory' ? fs.constants.X_OK : 0));
    return {assurance: 'administrator-mount-contract', localIdentity: signature(fs.statSync(p,{bigint:true}))};
  }
  let result;
  try {
    result = JSON.parse(execFileSync(c.probe.argv[0], c.probe.argv.slice(1), {
      input: JSON.stringify({schemaVersion: 1, kind, path: p, storeRoot: store.root,
        hostRoot: store.hostRoot, qbitContainer: c.qbitContainer, qbitUser: c.qbitUser,
        arrContainers: c.arrContainers, nativeRoots: store.backends.map(b => {
          const st = realDirectory(b.pinRoot);
          return {hostPath: b.hostPinRoot, device: String(st.dev), inode: String(st.ino)};
        })}),
      timeout: 20000, maxBuffer: 16384, encoding: 'utf8', stdio: ['pipe', 'pipe', 'pipe']
    }));
  } catch { fail('PIN_NAMESPACE_PROBE_FAILED'); }
  const st = fs.statSync(p, {bigint: true});
  if (result.schemaVersion !== 1 || result.path !== p || result.arrUnexposed !== true ||
      result.qbitReadOnly !== true || result.readable !== true ||
      String(st.dev) !== result.device || String(st.ino) !== result.inode ||
      String(st.size) !== result.size) fail('PIN_NAMESPACE_MISMATCH');
}

// No mkdir, no copying, no relocation of a pre-existing pin. All roots must be
// provisioned and mapped beforehand. New data is linked, never moved.
function ensureIsolatedPin(target, metadata, h) {
  const c = config();
  absolute(target);
  const candidates = c.stores.filter(s => inside(target, s.mediaRoot));
  if (candidates.length !== 1) fail('PIN_STORE_NOT_UNIQUE');
  const store = candidates[0];
  const rootBefore = realDirectory(store.root);
  realDirectory(store.mediaRoot);
  if (fs.realpathSync(target) !== target) fail('MEDIA_IS_A_SYMLINK');
  const info = h.fileInfo(target);
  const before = identity(target);
  if ((before.mode & 0o444n) === 0n) fail('PIN_SOURCE_NOT_READABLE');
  if ((rootBefore.mode & 0o222n) === 0n || (rootBefore.mode & 0o111n) === 0n)
    fail('PIN_ROOT_NOT_WRITABLE');
  fs.accessSync(target, fs.constants.R_OK);
  fs.accessSync(store.root, fs.constants.W_OK | fs.constants.X_OK);
  const rel = path.posix.relative(store.mediaRoot, target);
  const physical = [];
  for (const b of store.backends) {
    realDirectory(b.mediaRoot); realDirectory(b.pinRoot);
    const p = path.posix.join(b.mediaRoot, rel);
    try {
      if (fs.realpathSync(p) !== p) fail('PIN_PHYSICAL_ALIAS');
      const st = identity(p);
      physical.push({backend: b, path: p, before: st});
    } catch (e) { if (e.code !== 'ENOENT') throw e; }
  }
  if (physical.length !== 1) fail('PIN_PHYSICAL_SOURCE_NOT_UNIQUE');
  const native = physical[0];
  if (native.before.size !== before.size) fail('PIN_PHYSICAL_SIZE_MISMATCH');
  if (native.before.dev !== fs.statSync(native.backend.pinRoot, {bigint: true}).dev)
    fail('PIN_PHYSICAL_FILESYSTEM_MISMATCH');
  if (c.mountContract) require('./storage-capability').verify(path.dirname(native.path), native.backend.pinRoot);
  probe(c, store, store.root, 'directory');
  const id = h.digest([target, info.device, info.inode, info.size, info.mtimeNs].join('|')).slice(0, 24);
  const name = '.pim-seed-' + id + '.keep';
  const pin = path.posix.join(store.root, name);
  const registry = path.join(h.BASE, 'state/guards', id + '.json');
  let previous = null;
  try { previous = JSON.parse(fs.readFileSync(registry, 'utf8')); }
  catch (e) { if (e.code !== 'ENOENT') throw e; }
  if (previous?.status === 'migrated') {
    const alias=previous.newPin;
    if (typeof alias!=='string' || path.dirname(alias)!==store.root ||
        path.basename(alias)!=='.pim-seed-'+previous.replacementGuard+'.keep') fail('PIN_MIGRATION_ALIAS_INVALID');
    validateIsolatedPin(alias,info,h.BASE);
    return alias;
  }
  if (previous && (!previous.identity || previous.pin !== pin || previous.status !== 'ready' || previous.storageVersion !== 2 ||
      previous.identity.device !== info.device || previous.identity.inode !== info.inode ||
      previous.identity.size !== info.size || previous.identity.mtimeNs !== info.mtimeNs ||
      previous.nativeIdentity !== signature(native.before)))
    fail('PIN_EXISTING_GUARD_REQUIRES_REVIEW');
  const created = !h.exists(pin);
  if (previous && created) fail('PIN_READY_BUT_MISSING');
  const nativePin = path.posix.join(native.backend.pinRoot, name);
  sameNativeMount(native.path, native.backend.pinRoot);
  let linkedIdentity;
  try {
    if (created) { fs.linkSync(native.path, nativePin); durable.syncDir(native.backend.pinRoot); } // EXDEV/EPERM/etc propagate: no copy fallback.
    linkedIdentity = identity(pin);
    if (signature(identity(target)) !== signature(before) || signature(linkedIdentity) !== signature(before))
      fail('PIN_IDENTITY_MISMATCH');
    const np = identity(nativePin);
    if (signature(identity(native.path)) !== signature(native.before) ||
        signature(np) !== signature(native.before) || np.nlink < 2n) fail('PIN_NATIVE_IDENTITY_MISMATCH');
    // Directory mtime/size necessarily change when linking. Compare identity.
    const current = realDirectory(store.root);
    if (current.dev !== rootBefore.dev || current.ino !== rootBefore.ino) fail('PIN_ROOT_CHANGED');
    probe(c, store, pin, 'file');
    if (signature(identity(target)) !== signature(before) || signature(identity(pin)) !== signature(before))
      fail('PIN_CHANGED_AFTER_PROBE');
    h.json(registry, {...metadata, id, pin, identity: info, storageVersion: 2,
      nativePin, nativeIdentity: signature(np),
      createdAt: previous?.createdAt || new Date().toISOString(),
      updatedAt: new Date().toISOString(), status: 'ready'});
    return pin;
  } catch (e) {
    // Never remove media or an existing pin. Remove only this invocation's link,
    // and only if it still names the inode that was actually linked.
    if (created && linkedIdentity) {
      try { const now = identity(pin);
        if (now.dev === linkedIdentity.dev && now.ino === linkedIdentity.ino) durable.unlink(pin);
      } catch { /* Uncertain cleanup leaves an extra hardlink, never deletes data. */ }
    }
    throw e;
  }
}

module.exports = {withConfigObservation, mountFor, sameNativeMount, config, inside, absolute, ensureIsolatedPin, validateIsolatedPin, probe};
