'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const ROOT = path.resolve(__dirname, '../release');

function setup(t) {
  const base = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), 'pim-runner-'));
  t.after(() => fs.rmSync(base, {recursive: true, force: true}));
  const downloads = path.join(base, 'downloads'), media = path.join(base, 'share', 'Films');
  const pins = path.join(base, 'share', '.pim-pins');
  const state = path.join(base, 'state');
  for (const dir of [downloads, media, pins, state]) fs.mkdirSync(dir, {recursive: true});
  const movie = path.join(media, 'Runner'); fs.mkdirSync(movie);
  const source = path.join(downloads, 'release.mkv'), target = path.join(movie, 'Runner.mkv');
  const bytes = Buffer.from('synthetic torrent bytes\n'.repeat(4096));
  fs.writeFileSync(source, bytes);
  fs.copyFileSync(source, target); // Arr import copies media: different inodes.
  const policy = path.join(base, 'probe.json'); fs.writeFileSync(policy, '{}');
  const config = {schemaVersion: 1, downloadsRoot: downloads, mediaRoots: [media],
    stores: [{root: pins, hostRoot: pins, mediaRoot: media, backends: [{mediaRoot: media, pinRoot: pins, hostPinRoot: pins}]}],
    qbitContainer: 'qbit', qbitUser: '99:100', arrContainers: ['radarr', 'sonarr'],
    probe: {argv: [process.execPath, path.join(__dirname, 'namespace-fixture.js'), policy]}};
  const cfg = path.join(base, 'config.json'); fs.writeFileSync(cfg, JSON.stringify(config));
  process.env.PIM_PIN_CONFIG = cfg; process.env.MIGRATOR_BASE = state;
  const corePath = path.join(ROOT, 'runtime/radarr/active-core.js');
  delete require.cache[require.resolve(corePath)];
  const core = require(corePath);
  const hash = 'a'.repeat(40);
  const event = {app: 'radarr', title: 'synthetic', source, target, entityId: 1, fileId: 2, downloadId: hash};
  const torrent = {hash, save_path: downloads, state: 'stalledUP', progress: 1,
    files: [{name: 'release.mkv', index: 0, priority: 1, progress: 1}]};
  const calls = []; let checking = 0;
  const api = {
    torrents: [torrent],
    async snapshot() { return this.torrents.map(t => ({...t, files: t.files.map(f => ({...f}))})); },
    async call(endpoint, params = {}, mutate = false) {
      calls.push({endpoint, mutate});
      const selected = this.torrents.filter(t => (params.hashes || '').split('|').includes(t.hash));
      if (endpoint === '/torrents/stop') for (const t of selected) t.state = 'stoppedUP';
      else if (endpoint === '/torrents/start') for (const t of selected) t.state = 'stalledUP';
      else if (endpoint === '/torrents/recheck') {
        for (const t of selected) for (const f of t.files)
          assert.deepEqual(fs.readFileSync(path.join(t.save_path, f.name)), bytes);
        checking = 1;
      } else if (endpoint === '/torrents/info') {
        if (checking) { checking--; return selected.map(t => ({...t, state: 'checkingUP'})); }
        return selected.map(t => ({...t}));
      } else if (endpoint !== '/torrents/setForceStart') throw new Error('forbidden fake endpoint');
    }
  };
  const verify = async () => ({app: 'radarr', entityId: 1, fileId: 2, originalMediaPath: target});
  const txFile = path.join(state, 'tx.json');
  return {base, downloads, media, pins, state, source, target, bytes, config, cfg, policy,
    core, event, torrent, api, calls, verify, txFile,
    saveConfig() { fs.writeFileSync(cfg, JSON.stringify(config)); },
    run() { return core.migrate(event, api, txFile, verify, {recheckTimeout: 2000}); }};
}
function unchanged(f) {
  assert.equal(fs.lstatSync(f.source).isSymbolicLink(), false);
  assert.deepEqual(fs.readFileSync(f.source), f.bytes);
  assert.deepEqual(fs.readFileSync(f.target), f.bytes);
  assert.equal(f.calls.some(c => c.mutate), false);
}


module.exports = {setup, unchanged};
