'use strict';
// A separate process permits the existing synchronous ensurePin() contract to
// remain unchanged while the host performs the read-only namespace proof.
const fs = require('node:fs');
const net = require('node:net');
const socketPath = process.argv[2];
const request = fs.readFileSync(0, 'utf8');
if (!socketPath || Buffer.byteLength(request) > 16384) process.exit(2);
const socket = net.createConnection(socketPath);
let data = '';
socket.setTimeout(18000);
socket.on('connect', () => socket.write(request + '\n'));
socket.on('data', chunk => {
  data += chunk.toString('utf8');
  if (Buffer.byteLength(data) > 16384) { socket.destroy(); process.exit(3); }
  if (data.includes('\n')) {
    socket.end();
    try {
      const result = JSON.parse(data.slice(0, data.indexOf('\n')));
      if (result.error) process.exit(4);
      process.stdout.write(JSON.stringify(result));
    } catch { process.exit(5); }
  }
});
socket.on('timeout', () => { socket.destroy(); process.exit(6); });
socket.on('error', () => process.exit(7));
socket.on('end', () => { if (!data.includes('\n')) process.exit(8); });
