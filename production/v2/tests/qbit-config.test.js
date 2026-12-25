'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { readSecret, loadClient } = require('../qbit-config');

test('qbit-config reads valid single-line secret and encodes special characters', (t) => {
  const dir = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), 'v2-qbit-cfg-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const secretPath = path.join(dir, 'qbit-password');
  fs.writeFileSync(secretPath, 'p@ss:w0rd/#?%\n', { mode: 0o600 });
  const cfgPath = path.join(dir, 'effective.json');
  fs.writeFileSync(
    cfgPath,
    JSON.stringify({
      qbit: {
        base: 'http://127.0.0.1:8080',
        username: 'seedrelay',
        secretFile: secretPath,
      },
    }),
  );
  const result = loadClient({ SEEDRELAY_CONFIG: cfgPath });
  assert.equal(result.torrentClients.length, 1);
  assert.ok(result.torrentClients[0].startsWith('qbittorrent:http://'));
  const parsed = new URL(result.torrentClients[0].slice(12));
  assert.equal(decodeURIComponent(parsed.username), 'seedrelay');
  assert.equal(decodeURIComponent(parsed.password), 'p@ss:w0rd/#?%');
});

test('qbit-config rejects symlink, oversized, empty, and multiline secrets', (t) => {
  const dir = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), 'v2-qbit-sec-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  const realSecret = path.join(dir, 'real');
  fs.writeFileSync(realSecret, 'valid-secret');
  const symlinkSecret = path.join(dir, 'link');
  fs.symlinkSync(realSecret, symlinkSecret);
  assert.throws(() => readSecret(symlinkSecret), /SECRET_FILE/);

  const bigSecret = path.join(dir, 'big');
  fs.writeFileSync(bigSecret, 'a'.repeat(5000));
  assert.throws(() => readSecret(bigSecret), /SECRET_FILE/);

  const emptySecret = path.join(dir, 'empty');
  fs.writeFileSync(emptySecret, '   \n');
  assert.throws(() => readSecret(emptySecret), /SECRET_VALUE/);

  const multiSecret = path.join(dir, 'multi');
  fs.writeFileSync(multiSecret, 'first\nsecond');
  assert.throws(() => readSecret(multiSecret), /SECRET_VALUE/);

  assert.throws(() => readSecret('relative/secret'), /SECRET_FILE/);
  assert.throws(() => readSecret(path.join(dir, 'missing')), /SECRET_FILE/);
});
