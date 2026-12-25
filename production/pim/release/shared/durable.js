'use strict';
const fs = require('node:fs'), path = require('node:path'), crypto = require('node:crypto');
function syncDir(p) { const fd=fs.openSync(p,'r'); try {fs.fsyncSync(fd);} finally {fs.closeSync(fd);} }
function ensureDirectory(dir) {
 const missing=[];let p=dir;
 while(!fs.existsSync(p)){missing.push(p);const parent=path.dirname(p);if(parent===p)break;p=parent;}
 fs.mkdirSync(dir,{recursive:true,mode:0o770});
 for(const created of missing.reverse()){syncDir(path.dirname(created));syncDir(created);}
}
function json(file,value,maxBytes=63_999_999) {
 const bytes=JSON.stringify(value,null,2)+'\n';
 // Same upper bound as the Python supervisor. Keep events and jobs at 1 MiB.
 if (Buffer.byteLength(bytes)>maxBytes) throw Error('JOURNAL_TOO_LARGE');
 ensureDirectory(path.dirname(file));
 const tmp=file+'.'+process.pid+'.'+crypto.randomBytes(8).toString('hex')+'.tmp';
 const fd=fs.openSync(tmp,'wx',0o660);
 try {fs.writeFileSync(fd,bytes);fs.fsyncSync(fd);} finally {fs.closeSync(fd);}
 fs.renameSync(tmp,file);syncDir(path.dirname(file));
}
function rename(a,b) {fs.renameSync(a,b);syncDir(path.dirname(b));if(path.dirname(a)!==path.dirname(b))syncDir(path.dirname(a));}
function unlink(p) {fs.unlinkSync(p);syncDir(path.dirname(p));}
function symlink(a,b) {fs.symlinkSync(a,b);syncDir(path.dirname(b));}
module.exports={json,rename,unlink,symlink,syncDir,ensureDirectory};
