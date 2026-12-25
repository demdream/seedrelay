'use strict';
const fs=require('node:fs'),path=require('node:path');
const {config,absolute,inside}=require('./pin-policy');
const {fileInfo,torrentFilePath}=require('./paths');
const {unrelatedMissingLegacyPin}=require('./missing-reference');
function fail(code){throw Object.assign(new Error(code),{code});}
function resolve(p,c=config()){
 const seen=new Set(),allowed=[c.downloadsRoot,...c.mediaRoots,...c.stores.map(s=>s.root)];
 for(let i=0;i<32;i++){
  absolute(p);
  if(seen.has(p)||!allowed.some(r=>inside(p,r)))fail('REFERENCE_ESCAPE_OR_CYCLE');
  seen.add(p);
  if(!fs.lstatSync(p).isSymbolicLink()){fileInfo(p);return p;}
  const raw=fs.readlinkSync(p);p=path.posix.isAbsolute(raw)?raw:path.posix.resolve(path.posix.dirname(p),raw);
 }
 fail('REFERENCE_CHAIN_LIMIT');
}
function observe(torrents,c=config(),selectedIdentity=null){
 const owners=new Map(),allPaths=new Set(),seen=new Set();
 const structure=[];
 for(const t of torrents){
  if(!/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/i.test(t.hash)||seen.has(t.hash.toLowerCase())||!Array.isArray(t.files))fail('QBIT_REFERENCE_UNKNOWN');
  seen.add(t.hash.toLowerCase());
  const files=[];
  for(const f of t.files){
   files.push([f.name,f.index,f.size,f.priority]);
   const p=torrentFilePath(t,f);let target;
   try{target=resolve(p,c);}catch(e){if(e.code==='ENOENT'&&selectedIdentity&&unrelatedMissingLegacyPin(p,selectedIdentity))continue;throw e;}
   allPaths.add(p);
   if(!owners.has(target))owners.set(target,new Set());owners.get(target).add(t.hash.toLowerCase());
  }
  structure.push([t.hash.toLowerCase(),t.save_path,files.sort((a,b)=>JSON.stringify(a).localeCompare(JSON.stringify(b)))]);
 }
 const links=[],deadline=Date.now()+60000;let count=0;
 function walk(dir){
  if(fs.realpathSync(dir)!==dir||!fs.lstatSync(dir).isDirectory())fail('REFERENCE_ROOT_ALIAS');
  for(const name of fs.readdirSync(dir)){
   if(++count>200000||Date.now()>deadline)fail('REFERENCE_SCAN_INCOMPLETE');
   const p=path.posix.join(dir,name),st=fs.lstatSync(p);
   if(st.isSymbolicLink()){try{links.push({path:p,raw:fs.readlinkSync(p),target:resolve(p,c)});}catch(e){if(!(e.code==='ENOENT'&&selectedIdentity&&unrelatedMissingLegacyPin(p,selectedIdentity)))throw e;}}
   else if(st.isDirectory())walk(p);
  }
 }
 for(const root of new Set([...(c.referenceRootsPim||[c.downloadsRoot,...c.mediaRoots]),...c.stores.map(s=>s.root)]))walk(root);
 return {owners,links,allPaths,structure:JSON.stringify(structure.sort((a,b)=>a[0].localeCompare(b[0])))};
}
module.exports={resolve,observe};
