'use strict';
const fs = require('node:fs');
const path = require('node:path');
const {config, withConfigObservation, inside, absolute} = require('./pin-policy');
function fail(code) { const e = new Error(code); e.code = code; throw e; }
function mapUnder(value, from, to) {
  absolute(value); absolute(from); absolute(to);
  if (!inside(value, from) || value === from) fail('INVALID_OR_UNMAPPED_PATH');
  return to + value.slice(from.length);
}
let observation = null;
function withPathObservation(fn) {
  if (observation) return fn();
  observation = new Map();
  try { return withConfigObservation(fn); } finally { observation = null; }
}
function fileInfo(p) {
  if (observation && observation.has(p)) {
    const entry = observation.get(p);
    if (entry.error) throw entry.error;
    return entry.value;
  }
  try {
    const value = readFileInfo(p);
    if (observation) observation.set(p, {value});
    return value;
  } catch (error) {
    if (observation) observation.set(p, {error});
    throw error;
  }
}
function readFileInfo(p) {
  absolute(p);
  const c = config();
  const allowed = [c.downloadsRoot, ...c.mediaRoots, ...c.stores.map(s => s.root)];
  if (!allowed.some(root => inside(p, root))) fail('PATH_OUTSIDE_ALLOWED_ROOTS');
  const real = fs.realpathSync(p);
  if (!allowed.some(root => inside(real, root))) fail('REALPATH_OUTSIDE_ALLOWED_ROOTS');
  const s = fs.statSync(p, {bigint: true});
  if (!s.isFile()) fail('NOT_A_REGULAR_FILE');
  return {path: p, realpath: real, size: String(s.size), device: String(s.dev),
    inode: String(s.ino), mtimeNs: String(s.mtimeNs), symlink: fs.lstatSync(p).isSymbolicLink()};
}
function sameFile(a, b) { return a.inode !== '0' && a.device === b.device && a.inode === b.inode; }
function torrentFilePath(t, f) {
  const root = config().downloadsRoot;
  absolute(t.save_path);
  if (!inside(t.save_path, root) || typeof f.name !== 'string' ||
      path.posix.isAbsolute(f.name) || f.name.split('/').some(x => !x || x === '.' || x === '..') ||
      /[\x00-\x1f]/.test(f.name)) fail('UNSAFE_TORRENT_PATH');
  return path.posix.join(t.save_path, f.name);
}
module.exports = {withPathObservation, fileInfo, sameFile, mapUnder, torrentFilePath};
