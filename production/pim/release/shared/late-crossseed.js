'use strict';
// Conservative retirement of cross-seeds injected AFTER a committed PIM import.
// Never touches files, stops torrents, deletes torrents or rechecks data.
// Every candidate requires an original protected by a READY v2 guard,
// a stable isolated pin, the same single-file path, and a completed seed.
// Defaults disabled; all failures leave the torrent in its existing category.
const fs = require('node:fs');
const path = require('node:path');
const {loadPolicy} = require('./seed-category');

const SETTINGS_PATH = '/pim-config/late-crossseed.json';
const POLICY_PATH = process.env.PIM_POST_IMPORT_CATEGORIES_FILE || '/pim-config/post-import-categories.json';
const PIN_PATH = process.env.PIM_PIN_CONFIG || '/pim-config/pins.json';
const HASH = /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/;
const PIN = /^\.pim-seed-[a-f0-9]{24}\.keep$/;
function fail(code) { throw Object.assign(new Error(code), {code}); }
function cleanRoot(root) {
  if (typeof root !== 'string' || !root.startsWith('/') || /[\x00-\x1f]/.test(root)) return null;
  const trimmed = root.replace(/\/+$/, '');
  if (!trimmed || trimmed.split('/').slice(1).some(seg => !seg || seg === '.' || seg === '..')) return null;
  return trimmed;
}
function within(p, root) {
  const r = cleanRoot(root);
  const v = cleanRoot(p);
  return Boolean(r && v && (v === r || v.startsWith(r + '/')));
}
function errorState(s) { return /checking|error|missing|moving|allocating/i.test(s||''); }
function readJson(tree, file, limit=65536) {
  const st=tree.lstatSync(file);
  if (!st.isFile() || st.isSymbolicLink() || st.size>limit) fail('LATE_INVALID_CONFIG_OR_GUARD');
  return JSON.parse(tree.readFileSync(file,'utf8'));
}
function settings(filename=SETTINGS_PATH, tree=fs) {
  if (!tree.existsSync(filename)) return {enabled:false,intervalMinutes:30};
  const c=readJson(tree,filename,4096);
  const keys=Object.keys(c).sort().join(',');
  if (keys!=='dryRun,enabled,intervalMinutes,maxChangesPerRun,minAgeSeconds,schema' ||
      c.schema!==1 || typeof c.enabled!=='boolean' || typeof c.dryRun!=='boolean' ||
      !Number.isInteger(c.intervalMinutes)||c.intervalMinutes<5||c.intervalMinutes>1440 ||
      !Number.isInteger(c.maxChangesPerRun)||c.maxChangesPerRun<1||c.maxChangesPerRun>5 ||
      !Number.isInteger(c.minAgeSeconds)||c.minAgeSeconds<300||c.minAgeSeconds>86400)
    fail('LATE_CONFIG_INVALID');
  return c;
}
function indexReadyGuards(tree, root) {
  const map=new Map();
  for(const app of ['sonarr','radarr']) {
    const dir=path.join(root,app,'state','guards');
    for(const name of tree.readdirSync(dir).filter(x=>/^[a-f0-9]{24}\.json$/.test(x))) {
      let guard;
      try {guard=readJson(tree,path.join(dir,name));} catch {fail('LATE_GUARD_UNREADABLE');}
      if(guard?.app!==app || guard.status!=='ready' || guard.storageVersion!==2 ||
         guard.id+'.json'!==name || !guard.pin ||
         !Array.isArray(guard.hashes) || !guard.hashes.length ||
         !guard.hashes.every(h=>HASH.test(h)) ||
         !guard.identity?.size || !guard.nativePin) continue;
      const k=app+':'+guard.pin, prev=map.get(k)||[];
      prev.push(guard);map.set(k,prev);
    }
  }
  return map;
}
function statSignature(st) { return [st.dev,st.ino,st.size,st.mtimeNs].map(String).join(':'); }
function guardSignature(identity) {
  if (!identity || !['device','inode','size','mtimeNs'].every(k=>typeof identity[k]==='string' && /^\d+$/.test(identity[k]))) return null;
  return [identity.device,identity.inode,identity.size,identity.mtimeNs].join(':');
}
function validPin(tree, guard, t, pinConfig, app) {
  try {
    if (!t.content_path || !tree.lstatSync(t.content_path).isSymbolicLink() ||
        tree.readlinkSync(t.content_path)!==guard.pin) return null;
    // Storage roots are resolved exclusively from pins.json, never by
    // hardcoded disks, user shares or guessed directory names.
    const store=pinConfig.stores.filter(s=>within(guard.pin,s.root) &&
      within(guard.originalMediaPath,s.mediaRoot) &&
      s.backends?.some(b=>within(guard.nativePin,b.pinRoot)));
    if(store.length!==1 || !PIN.test(path.basename(guard.pin))) return null;
    const p=tree.lstatSync(guard.pin,{bigint:true}), n=tree.lstatSync(guard.nativePin,{bigint:true});
    if(!p.isFile()||!n.isFile()||p.isSymbolicLink()||n.isSymbolicLink() ||
       p.size!==n.size||statSignature(p)!==guardSignature(guard.identity)||
       statSignature(n)!==guard.nativeIdentity || p.size>BigInt(Number.MAX_SAFE_INTEGER)) return null;
    return Number(p.size);
  } catch {return null;}
}
function snapshotOK(t, policy, nowSeconds, minAge) {
  return t && HASH.test(t.hash||'') &&
    t.category===policy.source && t.save_path===policy.savePath &&
    within(t.content_path,policy.savePath) &&
    t.progress===1 && t.amount_left===0 && typeof t.auto_tmm==='boolean' &&
    !errorState(t.state) && Number.isFinite(t.added_on) &&
    t.added_on<=nowSeconds-minAge;
}
function fileOK(files, contentPath, size) {
  return Array.isArray(files) && files.length===1 &&
    files[0].priority>0 && files[0].progress===1 &&
    files[0].size===size &&
    files[0].name===path.basename(contentPath);
}

async function reconcileLate(options={}) {
  const tree=options.fs||fs;
  const cfg=options.settings||settings(options.settingsPath||SETTINGS_PATH,tree);
  if(!cfg.enabled) return {status:'DISABLED',changed:0};
  const policy=options.policy || loadPolicy(options.policyPath||POLICY_PATH);
  const pins=options.pinConfig || readJson(tree,options.pinConfigPath||PIN_PATH);
  if(!policy?.enabled || !policy.rules?.radarr || !policy.rules?.sonarr ||
     !cleanRoot(policy.rules.radarr.savePath) || !cleanRoot(policy.rules.sonarr.savePath) ||
     !Array.isArray(pins?.stores) || !pins.stores.length ||
     !pins.stores.every(store=>cleanRoot(store?.root))) fail('LATE_POLICY_UNAVAILABLE');
  const api=options.api || await require('./qbit-client').connect();
  const now=Math.floor((options.now===undefined?Date.now():options.now)/1000);
  const [all,cats]=await Promise.all([
    api.call('/torrents/info',{}),api.call('/torrents/categories',{})
  ]);
  if(!Array.isArray(all)||all.length>10000) fail('LATE_INVALID_TORRENT_SNAPSHOT');
  const stateRoot=options.stateRoot||'/pim-state';
  const guards=indexReadyGuards(tree,stateRoot);
  const byHash=new Map();
  for(const t of all) {
    if(!HASH.test(t.hash||'')||byHash.has(t.hash)) fail('LATE_DUPLICATE_OR_BAD_HASH');
    byHash.set(t.hash,t);
  }
  const candidates=[], skipped={unproven:0,invalid:0,files:0,tooRecent:0};
  for(const t of all) {
    const app=t.category==='series'?'sonarr':t.category==='movies'?'radarr':null;
    if(!app) continue;
    let link;
    try { if(!tree.lstatSync(t.content_path).isSymbolicLink()) continue;
      link=tree.readlinkSync(t.content_path); }
    catch {continue;}
    if(!pins.stores.some(store=>within(link,store.root)))continue;
    const rule=policy.rules[app];
    if(!snapshotOK(t,rule,now,cfg.minAgeSeconds)){
      skipped.tooRecent++;continue;
    }
    if(cats[rule.target]?.savePath!==rule.savePath) {skipped.invalid++;continue;}
    const matches=guards.get(app+':'+link)||[];
    if(matches.length!==1) {skipped.unproven++;continue;}
    const guard=matches[0], pinSize=validPin(tree,guard,t,pins,app);
    if(pinSize===null) {skipped.invalid++;continue;}
    const originals=guard.hashes.map(h=>byHash.get(h)).filter(orig=>
      orig && orig.category===rule.target && orig.content_path===t.content_path &&
      orig.save_path===rule.savePath && orig.progress===1 && orig.amount_left===0 &&
      !errorState(orig.state) && orig.hash!==t.hash);
    if(originals.length!==1) {skipped.unproven++;continue;}
    const files=await api.call('/torrents/files',{hash:t.hash});
    const oFiles=await api.call('/torrents/files',{hash:originals[0].hash});
    if(!fileOK(files,t.content_path,pinSize)||!fileOK(oFiles,t.content_path,pinSize)){
      skipped.files++;continue;
    }
    candidates.push({hash:t.hash,app,rule,guard,pinSize,original:originals[0].hash,
      snapshot:{category:t.category,auto_tmm:t.auto_tmm,save_path:t.save_path,
        content_path:t.content_path,progress:t.progress,amount_left:t.amount_left}});
  }
  candidates.sort((a,b)=>a.hash.localeCompare(b.hash));
  const summary={status:cfg.dryRun?'DRY_RUN':'APPLIED',scanned:all.length,
    eligible:candidates.length,changed:0,skipped,hashes:candidates.map(c=>c.hash)};
  if(cfg.dryRun) return summary;
  const max=cfg.maxChangesPerRun;
  for(const c of candidates.slice(0,max)) {
    const get=async hash=>{
      const list=await api.call('/torrents/info',{hashes:hash});
      if(!Array.isArray(list)||list.length!==1||list[0].hash!==hash)fail('LATE_TORRENT_CHANGED');
      return list[0];
    };
    async function verify(expected,auto) {
      const t=await get(c.hash),original=await get(c.original);
      const currentCats=await api.call('/torrents/categories',{});
      if(currentCats?.[c.rule.target]?.savePath!==c.rule.savePath ||
         t.category!==expected || t.auto_tmm!==auto ||
         t.save_path!==c.snapshot.save_path || t.content_path!==c.snapshot.content_path ||
         t.progress!==1 || t.amount_left!==0 || errorState(t.state) ||
         original.category!==c.rule.target || original.content_path!==t.content_path ||
         original.save_path!==c.snapshot.save_path ||
         original.progress!==1 || original.amount_left!==0 || errorState(original.state) ||
         !fileOK(await api.call('/torrents/files',{hash:t.hash}),t.content_path,c.pinSize) ||
         !fileOK(await api.call('/torrents/files',{hash:original.hash}),t.content_path,c.pinSize))
        fail('LATE_PROOF_CHANGED');
      // Re-read the guard and both persistent identities after the last awaited
      // API read, immediately before returning to the mutation boundary.
      // External actors are not locked by this check.
      let current;
      try {
        const matches=indexReadyGuards(tree,stateRoot).get(c.app+':'+c.guard.pin)||[];
        if(matches.length!==1) fail('LATE_PROOF_CHANGED');
        current=matches[0];
      } catch { fail('LATE_PROOF_CHANGED'); }
      if(current?.status!=='ready' || JSON.stringify(current)!==JSON.stringify(c.guard) ||
         validPin(tree,current,t,pins,c.app)!==c.pinSize)
        fail('LATE_PROOF_CHANGED');
      return t;
    }
    // We never replay an uncertain mutation. A subsequent periodic pass will
    // observe and reconcile any known intermediate state, without guessing.
    await verify(c.rule.source,c.snapshot.auto_tmm);
    if(c.snapshot.auto_tmm){
      await api.call('/torrents/setAutoManagement',{hashes:c.hash,enable:'false'},true);
      await verify(c.rule.source,false);
    }
    await api.call('/torrents/setCategory',{hashes:c.hash,category:c.rule.target},true);
    await verify(c.rule.target,false);
    summary.changed++;
  }
  return summary;
}
module.exports={settings,reconcileLate,cleanRoot,within};
