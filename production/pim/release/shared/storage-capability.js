'use strict';
const fs = require('node:fs'), path = require('node:path'), crypto = require('node:crypto');
// Probe the exact two parent directories, including Btrfs subvolume / ZFS dataset
// boundaries. st_dev alone is insufficient. Never link or modify a media file.
function verify(sourceParent, pinParent) {
  const policy = require('./pin-policy');
  for (const p of [sourceParent,pinParent]) {
    if (fs.realpathSync(p)!==p || !fs.lstatSync(p).isDirectory()) throw Error('CAPABILITY_DIRECTORY_ALIAS');
    fs.accessSync(p,fs.constants.R_OK|fs.constants.W_OK|fs.constants.X_OK);
  }
  policy.sameNativeMount(sourceParent,pinParent);
  const name='.seedrelay-capability-'+crypto.randomBytes(16).toString('hex');
  const source=path.join(sourceParent,name), dest=path.join(pinParent,name);
  let created, linked;
  try {
    const fd=fs.openSync(source,'wx',0o600);
    try { fs.writeSync(fd,'SeedRelay synthetic hardlink probe\n');fs.fsyncSync(fd);created=fs.fstatSync(fd,{bigint:true}); }
    finally { fs.closeSync(fd); }
    fs.linkSync(source,dest);linked=fs.lstatSync(dest,{bigint:true});
    if(created.dev!==linked.dev||created.ino!==linked.ino||linked.nlink!==2n||!fs.readFileSync(source).equals(fs.readFileSync(dest))) throw Error('CAPABILITY_LINK_INVALID');
    fs.unlinkSync(source);created=null;
    if(fs.statSync(dest).nlink!==1||!fs.readFileSync(dest).length) throw Error('CAPABILITY_RETENTION_INVALID');
    return {hardlink:true,domain:'tested-parent-pair'};
  } finally {
    for(const [p,expected] of [[source,created],[dest,linked]]) if(expected) {
      const actual=fs.lstatSync(p,{bigint:true});
      if(actual.dev!==expected.dev||actual.ino!==expected.ino) throw Error('CAPABILITY_CLEANUP_IDENTITY');
      fs.unlinkSync(p);
    }
  }
}
module.exports={verify};
