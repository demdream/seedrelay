'use strict';
const {createHash} = require('node:crypto');
function fingerprint(torrents, legacy = false){
 const canonical = serialize(torrents);
 return legacy ? canonical : 'sha256:' + createHash('sha256').update(canonical).digest('hex');
}
function serialize(torrents){
 if(!Array.isArray(torrents))throw Error('QBIT_STRUCTURE_UNKNOWN');
 const seen=new Set();return JSON.stringify(torrents.map(t=>{
  const h=String(t.hash||'').toLowerCase();
  if(!/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(h)||seen.has(h)||!Array.isArray(t.files))throw Error('QBIT_STRUCTURE_UNKNOWN');seen.add(h);
  return [h,t.save_path,t.files.map(f=>[f.index,f.name,f.size,f.priority]).sort((a,b)=>JSON.stringify(a).localeCompare(JSON.stringify(b)))];
 }).sort((a,b)=>a[0].localeCompare(b[0])));
}
async function assertStructure(tx,api){if(fingerprint(await api.snapshot(), tx.qbitStructure?.startsWith("["))!==tx.qbitStructure)throw Object.assign(new Error('QBIT_STRUCTURE_CHANGED'),{code:'QBIT_STRUCTURE_CHANGED'});}
module.exports={fingerprint,assertStructure};
