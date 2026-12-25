'use strict';
// One-shot audit/repair of historical PIM torrents, executed inside an
// authorized PIM worker namespace. No filesystem writes, no recheck/stop/delete,
// and NEVER retry an uncertain qBittorrent POST. Defaults to audit-only.
// Usage: node - --audit | node - --apply 5
// Environment: PIM_RECONCILE_POLICY_JSON, PIM_RECONCILE_BACKUP_RECEIPT (apply).
const fs=require('node:fs');
const mode=process.argv[2], limit=Number(process.argv[3]||0);
function fail(code){throw Object.assign(new Error(code),{code})}
function ok(value,code){if(!value)fail(code)}
function read(file){return JSON.parse(fs.readFileSync(file,'utf8'))}
function list(dir){try{return fs.readdirSync(dir).filter(p=>p.endsWith('.json'))}catch{return []}}
function inside(p,root){if(typeof p!=='string'||typeof root!=='string')return false;const r=root.replace(/\/+$/,''),v=p.replace(/\/+$/,'');return Boolean(r)&&r.startsWith('/')&&(v===r||v.startsWith(r+'/'))}
ok(['--audit','--apply'].includes(mode)&&Number.isInteger(limit)&&limit>=0&&limit<=200,'ARGUMENT');
const policy=JSON.parse(process.env.PIM_RECONCILE_POLICY_JSON||'null');
ok(policy?.schema===1&&policy.enabled===true&&policy.rules&&
 Object.keys(policy.rules).sort().join(',')==='radarr,sonarr','POLICY');
for(const [app,r] of Object.entries(policy.rules)){
 ok(r&&Object.keys(r).sort().join(',')==='savePath,source,target'&&
 r.source===(app==='sonarr'?'series':'movies')&&
 /^[a-zA-Z0-9][\w.-]{0,63}$/.test(r.target)&&r.target!==r.source&&
 typeof r.savePath==='string'&&r.savePath.startsWith('/data/')&&
 !r.savePath.split('/').some(s=>s==='..'||s==='.'),'RULE');
}
if(mode==='--apply')ok(limit>0&&/^sonarr-qbit-reconcile-20\d{6}-\d{6}$/.test(
 process.env.PIM_RECONCILE_BACKUP_RECEIPT||''),'BACKUP_RECEIPT_REQUIRED');

function indexHistory(){
 const tx=new Map(),guard=new Map(),oldGuard=new Map(),mig=new Map();
 function push(map,key,value){const a=map.get(key)||[];a.push(value);map.set(key,a)}
 for(const app of ['sonarr','radarr']){
  const state='/pim-state/'+app+'/state/';
  const transactions=state+(app==='sonarr'?'transactions-v2/':'transactions/');
  for(const name of list(transactions)){
   let t;try{t=read(transactions+name)}catch{continue}
   if(t.phase!=='done')continue;
   for(const o of t.originals||[])push(tx,app+':'+o.hash,t);
  }
  for(const name of list(state+'guards/')){
   let g;try{g=read(state+'guards/'+name)}catch{continue}
   if(g.app!==app||!g.pin)continue;
   push(g.status==='ready'?guard:oldGuard,app+':'+g.pin,g);
  }
  for(const name of list(state+'pin-migrations/')){
   let m;try{m=read(state+'pin-migrations/'+name)}catch{continue}
   if(m.phase==='committed'&&m.kind==='pin-relocation'&&m.oldPin&&m.newPin)
    push(mig,app+':'+m.oldPin,m);
  }
 }
 return {tx,guard,oldGuard,mig};
}
function proof(t,idx){
 const app=t.category==='series'?'sonarr':t.category==='movies'?'radarr':null;
 if(!app)return null;
 const rule=policy.rules[app];
 if(t.category!==rule.source||t.save_path!==rule.savePath||
    !inside(t.content_path||'',rule.savePath)||
    t.progress!==1||t.amount_left!==0||
    typeof t.auto_tmm!=='boolean'||/checking|error|missing/i.test(t.state||''))return null;
 let pin;
 try{if(!fs.lstatSync(t.content_path).isSymbolicLink())return null;pin=fs.readlinkSync(t.content_path)}catch{return null}
 if(!pin.startsWith('/pim-pins/'))return null;
 const guards=idx.guard.get(app+':'+pin)||[];
 if(guards.length!==1)return null;
 const g=guards[0];
 if(g.status!=='ready'||g.storageVersion!==2||!g.hashes?.includes(t.hash)||!g.nativePin)return null;
 try{
  if(!fs.statSync(pin).isFile()||!fs.statSync(g.nativePin).isFile()||
     String(fs.statSync(pin).size)!==String(g.identity?.size)||
     fs.statSync(pin).size!==fs.statSync(g.nativePin).size)return null;
 }catch{return null}
 const proofs=[];
 for(const tx of idx.tx.get(app+':'+t.hash)||[]){
  for(const item of (tx.items||[]).filter(it=>it.path===t.content_path)){
   const oldPin=item.pin||tx.pin;
   if(!oldPin)continue;
   if(tx.pinStorageVersion===2&&oldPin===pin&&
      (tx.pin===pin||(tx.events||[]).some(e=>e.pin===pin))){
    proofs.push('direct');continue;
   }
   const oldGuards=idx.oldGuard.get(app+':'+oldPin)||[];
   if(oldGuards.length!==1||oldGuards[0].status!=='migrated'||
      !oldGuards[0].hashes?.includes(t.hash)||
      String(oldGuards[0].identity?.size)!==String(g.identity?.size))continue;
   for(const m of idx.mig.get(app+':'+oldPin)||[]){
    if(m.newPin===pin&&(m.links||[]).some(l=>l.path===t.content_path&&
       (l.raw===oldPin||l.target===oldPin)))proofs.push('relocated');
   }
  }
 }
 if(proofs.length!==1)return null;
 return {hash:t.hash,app,source:rule.source,target:rule.target,
   save_path:t.save_path,content_path:t.content_path,pin,
   proof:proofs[0],auto_tmm:t.auto_tmm};
}
function pinStable(c){
 try{return fs.lstatSync(c.content_path).isSymbolicLink()&&
  fs.readlinkSync(c.content_path)===c.pin&&fs.statSync(c.pin).isFile()}
 catch{return false}
}
function runningHashes(){
 const hashes=new Set();
 for(const name of list('/queue/jobs/')){
  let job;try{job=read('/queue/jobs/'+name)}catch{continue}
  if(job.state!=='RUNNING')continue;
  for(const file of job.batch||[]){
   let raw;try{raw=fs.readFileSync('/queue/events/'+file,'utf8')}catch{continue}
   for(const m of raw.matchAll(/(?:^|\n)(?:radarr|sonarr)_download_id=([0-9a-fA-F]{40,64})(?:\n|$)/g))
    hashes.add(m[1].toLowerCase());
  }
 }
 return hashes;
}
async function api(){
 const cfg=require('/config/config.js'),uris=cfg.torrentClients.filter(x=>x.startsWith('qbittorrent:'));
 ok(uris.length===1,'QBIT_CONFIG');
 const u=new URL(uris[0].slice(12)),origin=u.origin;
 const r=await fetch(origin+'/api/v2/auth/login',{
  method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded',Referer:origin},
  body:new URLSearchParams({username:decodeURIComponent(u.username),password:decodeURIComponent(u.password)}),
  signal:AbortSignal.timeout(15000)});
 const body=(await r.text()).trim();
 const cookie=r.headers.getSetCookie().map(x=>x.split(';')[0]).find(x=>/^(SID|QBT_SID_\d+)=.+$/.test(x));
 ok(cookie&&((r.status===204&&!body)||(r.status===200&&body==='Ok.')),'QBIT_AUTH');
 async function request(endpoint,params,method){
  const url=new URL(origin+'/api/v2/'+endpoint);
  if(method==='GET')for(const [k,v] of Object.entries(params||{}))url.searchParams.set(k,v);
  const req={method,headers:{Cookie:cookie,Referer:origin,Connection:'close'},signal:AbortSignal.timeout(15000)};
  if(method==='POST'){req.headers['Content-Type']='application/x-www-form-urlencoded';req.body=new URLSearchParams(params)}
  let rr;try{rr=await fetch(url,req)}catch{fail('QBIT_NETWORK_UNCERTAIN_'+endpoint.replaceAll('/','_'))}
  ok(rr.ok,'QBIT_HTTP_'+rr.status);
  if(method==='POST'){await rr.text();return}
  return rr.json();
 }
 return {get:(ep,p)=>request(ep,p,'GET'),post:(ep,p)=>request(ep,p,'POST')};
}
async function main(){
 const q=await api(),idx=indexHistory(),all=await q.get('torrents/info'),
  cats=await q.get('torrents/categories'),prefs=await q.get('app/preferences'),
  running=runningHashes();
 ok(prefs.category_changed_tmm_enabled===false,'TMM_CATEGORY_MOVE_POLICY');
 ok(Array.isArray(all)&&all.length<=10000,'QBIT_SNAPSHOT');
 const plan=[],unproven=[],unsafeFiles=[],missingCat=[],active=[];
 for(const t of all){
  if(!['series','movies'].includes(t.category))continue;
  let link;
  try{if(!fs.lstatSync(t.content_path).isSymbolicLink())continue;link=fs.readlinkSync(t.content_path)}
  catch{continue}
  if(!link.startsWith('/pim-pins/'))continue;
  const c=proof(t,idx);
  if(!c){unproven.push(t.hash);continue}
  if(running.has(t.hash)){active.push(t.hash);continue}
  if(cats[c.target]?.savePath!==c.save_path){missingCat.push(t.hash);continue}
  const files=await q.get('torrents/files',{hash:t.hash});
  if(!Array.isArray(files)||files.filter(f=>f.priority>0).length!==1){
   unsafeFiles.push(t.hash);continue;
  }
  plan.push(c);
 }
 plan.sort((a,b)=>a.hash.localeCompare(b.hash));
 const summary={total:all.length,provenAndEligible:plan.length,
  direct:plan.filter(x=>x.proof==='direct').length,
  relocated:plan.filter(x=>x.proof==='relocated').length,
  unproven:unproven.length,multipleSelected:unsafeFiles.length,
  missingCategory:missingCat.length,active:active.length};
 console.log('RECONCILE_AUDIT',JSON.stringify(summary));
 if(mode==='--audit'){
  console.log('RECONCILE_HASHES',JSON.stringify(plan.map(x=>x.hash)));
  console.log('RECONCILE_SKIPS',JSON.stringify({unproven,unsafeFiles,missingCat,active}));
  return;
 }
 ok(unproven.length===0&&missingCat.length===0&&unsafeFiles.length===0,'RECONCILE_NOT_CLEAN');
 const selected=plan.slice(0,limit);
 console.log('RECONCILE_START',JSON.stringify({selected:selected.length,backupReceipt:process.env.PIM_RECONCILE_BACKUP_RECEIPT}));
 let completed=0;
 for(const c of selected){
  const latest=await q.get('torrents/info',{hashes:c.hash});
  ok(latest.length===1&&latest[0].hash===c.hash,'HASH_CHANGED');
  const t=latest[0],again=proof(t,idx);
  ok(again&&again.pin===c.pin&&again.content_path===c.content_path&&
     again.target===c.target&&pinStable(c),'PROOF_CHANGED');
  const files=await q.get('torrents/files',{hash:c.hash});
  ok(Array.isArray(files)&&files.filter(f=>f.priority>0).length===1,'FILES_CHANGED');
  const initial={save_path:t.save_path,content_path:t.content_path,
    progress:t.progress,amount_left:t.amount_left};
  async function verify(cat,auto){
   const data=await q.get('torrents/info',{hashes:c.hash});
   ok(data.length===1&&data[0].hash===c.hash&&data[0].category===cat&&
     data[0].auto_tmm===auto&&Object.entries(initial).every(([k,v])=>data[0][k]===v)&&
     pinStable(c)&&!/checking|error|missing/i.test(data[0].state),'POST_VERIFY_CHANGED');
   return data[0];
  }
  await verify(c.source,t.auto_tmm);
  if(t.auto_tmm){
   await q.post('torrents/setAutoManagement',{hashes:c.hash,enable:'false'});
   await verify(c.source,false);
  }
  await q.post('torrents/setCategory',{hashes:c.hash,category:c.target});
  const result=await verify(c.target,false);
  completed++;
  console.log('RECONCILE_APPLIED',completed,c.hash.slice(0,12),c.app,c.proof,result.state);
 }
 console.log('RECONCILE_FINISHED',JSON.stringify({changed:completed,remainingBefore:plan.length}));
}
main().catch(error=>{console.error('RECONCILE_STOP',error.code||error.message);process.exitCode=2});
