'use strict';
const fs=require('node:fs'),path=require('node:path'),crypto=require('node:crypto');
const durable=require('./durable'),policy=require('./pin-policy'),paths=require('./paths'),refs=require('./references');
const digest=b=>crypto.createHash('sha256').update(b).digest('hex');
function fail(code){throw Object.assign(new Error(code),{code});}
function exists(p){try{fs.lstatSync(p);return true;}catch(e){if(e.code==='ENOENT')return false;throw e;}}
function same(a,b){return a.device===b.device&&a.inode===b.inode&&a.size===b.size&&a.mtimeNs===b.mtimeNs;}
function check(p,expected){if(!same(paths.fileInfo(p),expected))fail('MIGRATION_IDENTITY_CHANGED');}
function plan(guardFile,torrents){
 const c=policy.config();
 if(!(c.guardRootsPim||[]).includes(path.dirname(guardFile))||!/^[a-f0-9]{24}\.json$/.test(path.basename(guardFile)))fail('MIGRATION_GUARD_OUTSIDE_SCOPE');
 const raw=fs.readFileSync(guardFile),g=JSON.parse(raw);
 if(g.status!=='ready'||g.storageVersion===2)fail('MIGRATION_GUARD_NOT_LEGACY_READY');
 const source=paths.fileInfo(g.pin);
 if(source.symlink||!same(source,g.identity))fail('MIGRATION_LEGACY_PIN_INVALID');
 const stores=c.stores.filter(s=>policy.inside(g.pin,s.mediaRoot));if(stores.length!==1)fail('PIN_STORE_NOT_UNIQUE');
 policy.probe(c,stores[0],stores[0].root,'directory');
 const graph=refs.observe(torrents,c,source),links=graph.links.filter(l=>l.target===g.pin);
 if(links.some(l=>!graph.allPaths.has(l.path)))fail('MIGRATION_UNKNOWN_LINK_OWNER');
 const id=digest([g.pin,source.device,source.inode,source.size,source.mtimeNs].join('|')).slice(0,24);
 return {schemaVersion:1,kind:'pin-relocation',phase:'prepared',guardFile,guardRaw:raw.toString('base64'),
  oldPin:g.pin,identity:source,newPin:path.join(stores[0].root,'.pim-seed-'+id+'.keep'),newId:id,
  base:path.dirname(path.dirname(path.dirname(guardFile))),links,structure:graph.structure,
  configHash:digest(JSON.stringify(c)),createdAt:new Date().toISOString()};
}
function pin(tx){
 const g=JSON.parse(Buffer.from(tx.guardRaw,'base64'));
 const p=policy.ensureIsolatedPin(tx.oldPin,g,{BASE:tx.base,...paths,digest,json:durable.json,exists});
 if(p!==tx.newPin)fail('MIGRATION_PIN_PATH_CHANGED');check(p,tx.identity);
}
function switchLink(link,to,tx){
 const raw=fs.readlinkSync(link.path);
 if(raw===to)return;
 if(raw!==link.raw)fail('MIGRATION_LINK_CHANGED');
 check(link.path,tx.identity);
 const temp=link.path+'.pim-migration-'+tx.newId;
 if(exists(temp)){
  if(!fs.lstatSync(temp).isSymbolicLink()||fs.readlinkSync(temp)!==to)fail('MIGRATION_TEMP_COLLISION');
 }else durable.symlink(to,temp);
 durable.rename(temp,link.path);check(link.path,tx.identity);
}
async function apply(tx,txFile,api,options={}){
 const c=policy.config();
 if(!(c.journalRootsPim||[]).includes(path.dirname(txFile)))fail('MIGRATION_JOURNAL_OUTSIDE_SCOPE');
 if(exists(txFile)){const old=JSON.parse(fs.readFileSync(txFile));if(old.newId!==tx.newId||old.guardFile!==tx.guardFile||old.configHash!==tx.configHash)fail('MIGRATION_JOURNAL_COLLISION');}if(digest(JSON.stringify(c))!==tx.configHash)fail('MIGRATION_CONFIG_CHANGED');
 if(tx.phase==='rolled-back')fail('MIGRATION_ALREADY_ROLLED_BACK');
 check(tx.oldPin,tx.identity);
 const save=phase=>{tx.phase=phase;durable.json(txFile,tx);options.afterPhase?.(phase,tx);};
 const before=refs.observe(await api.snapshot(),c,tx.identity);
 if(before.structure!==tx.structure)fail('MIGRATION_QBIT_CHANGED');
 const expected=tx.links.map(l=>l.path).sort();
 const actual=before.links.filter(l=>l.target===tx.oldPin||l.target===tx.newPin).map(l=>l.path).sort();
 if(JSON.stringify(expected)!==JSON.stringify(actual))fail('MIGRATION_REFERENCE_SET_CHANGED');
 if(tx.phase==='committed'){check(tx.newPin,tx.identity);return tx;}
 if(!exists(txFile))save('prepared');
 pin(tx);save('pinned');
 for(const link of tx.links){switchLink(link,tx.newPin,tx);save('switching');}
 save('switched');
 policy.validateIsolatedPin(tx.newPin,tx.identity,tx.base);
 const after=refs.observe(await api.snapshot(),c,tx.identity);
 if(after.structure!==tx.structure)fail('MIGRATION_QBIT_CHANGED');
 if(JSON.stringify(after.links.filter(l=>l.target===tx.oldPin||l.target===tx.newPin).map(l=>l.path).sort())!==JSON.stringify(expected))fail('MIGRATION_REFERENCE_SET_CHANGED');
 for(const l of tx.links){if(fs.readlinkSync(l.path)!==tx.newPin)fail('MIGRATION_LINK_CHANGED');check(l.path,tx.identity);}
 check(tx.oldPin,tx.identity);save('verified');
 const current=fs.readFileSync(tx.guardFile),original=Buffer.from(tx.guardRaw,'base64');
 if(!current.equals(original)){
  const g=JSON.parse(current);if(g.status!=='migrated'||g.migrationId!==tx.newId)fail('MIGRATION_GUARD_CHANGED');
 }
 const old=JSON.parse(original);durable.json(tx.guardFile,{...old,status:'migrated',newPin:tx.newPin,replacementGuard:tx.newId,migrationId:tx.newId});
 save('committed');return tx;
}
function rollback(tx,txFile,options={}){
 if(!(policy.config().journalRootsPim||[]).includes(path.dirname(txFile)))fail('MIGRATION_JOURNAL_OUTSIDE_SCOPE');
 check(tx.oldPin,tx.identity);
 for(const link of [...tx.links].reverse()){
  const raw=fs.readlinkSync(link.path);
  if(raw===link.raw){check(link.path,tx.identity);continue;}
  if(raw!==tx.newPin)fail('MIGRATION_ROLLBACK_LINK_CHANGED');
  check(link.path,tx.identity);
  const tmp=link.path+'.pim-rollback-'+tx.newId;
  if(exists(tmp))fail('MIGRATION_TEMP_COLLISION');
  durable.symlink(link.raw,tmp);durable.rename(tmp,link.path);check(link.path,tx.identity);
 }
 const now=fs.readFileSync(tx.guardFile),old=Buffer.from(tx.guardRaw,'base64');
 if(!now.equals(old)){
  const g=JSON.parse(now);if(g.migrationId!==tx.newId)fail('MIGRATION_GUARD_CHANGED');
  durable.json(tx.guardFile,JSON.parse(old));
 }
 // Both hardlinks are retained: new consumers may have appeared. Neither data
 // nor mounts are removed as a side effect of rolling back this transaction.
 tx.phase='rolled-back';durable.json(txFile,tx);options.afterPhase?.('rolled-back',tx);return tx;
}
module.exports={plan,apply,rollback};
