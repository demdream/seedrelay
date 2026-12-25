'use strict';
// Fresh connections, bounded read recovery; uncertain POSTs are observed, never replayed.
function fail(code){throw Object.assign(new Error(code),{code});}
async function connect(options={}){
 const fetcher=options.fetch||globalThis.fetch,cfg=options.config||require(process.env.PIM_QBIT_CONFIG||'/config/config.js');
 const clients=cfg.torrentClients.filter(x=>x.startsWith('qbittorrent:'));if(clients.length!==1)fail('QBIT_CLIENT_NOT_UNIQUE');
 const url=new URL(clients[0].slice(12)),origin=url.origin;let cookie,lastSuccess=0;
 const readable=new Set(['/torrents/info','/torrents/files','/torrents/export','/torrents/categories','/app/version']);
 const writable=new Set(['/torrents/stop','/torrents/start','/torrents/recheck','/torrents/setForceStart','/torrents/setAutoManagement','/torrents/setCategory']);
 const sleep=options.sleep|| (ms=>new Promise(r=>setTimeout(r,ms)));
 function network(e,endpoint,method){console.error(JSON.stringify({status:'qbit-network-error',endpoint:endpoint.split('?')[0],method,name:e.name,cause:e.cause?.code||e.code||'UNKNOWN'}));return Object.assign(new Error('QBIT_NETWORK_ERROR'),{code:'QBIT_NETWORK_ERROR'});}
 async function request(endpoint,opts){try{return await fetcher(origin+'/api/v2'+endpoint,{redirect:'error',signal:AbortSignal.timeout(20000),...opts,headers:{...opts.headers,Connection:'close'}});}catch(e){throw network(e,endpoint,opts.method);}}
 async function login(){const r=await request('/auth/login',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded',Referer:origin},body:new URLSearchParams({username:decodeURIComponent(url.username),password:decodeURIComponent(url.password)})});let body;try{body=(await r.text()).trim();}catch(e){throw network(e,'/auth/login','POST');}const next=r.headers.getSetCookie().map(x=>x.split(';')[0]).find(x=>/^(SID|QBT_SID_\d+)=.+$/.test(x));if(!next||!((r.status===204&&!body)||(r.status===200&&body==='Ok.')))fail('QBIT_AUTH_FAILED');cookie=next;lastSuccess=Date.now();}
 async function readOnce(endpoint,params,renew=true){const qs=new URLSearchParams(params),r=await request(endpoint+(qs.size?'?'+qs:''),{method:'GET',headers:{Cookie:cookie,Referer:origin}});
  if(r.status===403&&renew){await r.text();await login();return readOnce(endpoint,params,false);}
  if(!r.ok){await r.text();fail('QBIT_HTTP_'+r.status);}
  try{const result=endpoint==='/torrents/export'?Buffer.from(await r.arrayBuffer()):endpoint==='/app/version'?await r.text():await r.json();lastSuccess=Date.now();return result;}catch(e){if(e instanceof SyntaxError)fail('QBIT_RESPONSE_INVALID');throw network(e,endpoint,'GET');}
 }
 async function read(endpoint,params){for(let n=0;;n++){try{return await readOnce(endpoint,params);}catch(e){if(e.code!=='QBIT_NETWORK_ERROR'||n>=2)throw e;await sleep(100*(n+1));}}}
 async function reconcile(endpoint,params){const hashes=String(params.hashes||'').split('|');if(!hashes.length||hashes.some(h=>!/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/i.test(h)))fail('QBIT_MUTATION_UNCERTAIN');
  for(let n=0;n<3;n++){const ts=await read('/torrents/info',{hashes:params.hashes});if(!Array.isArray(ts)||ts.length!==hashes.length||new Set(ts.map(t=>t.hash)).size!==hashes.length||ts.some(t=>!hashes.includes(t.hash)))fail('QBIT_MUTATION_UNCERTAIN');
   const proven=endpoint==='/torrents/stop'?ts.every(t=>/^(stopped|paused)/i.test(t.state)):endpoint==='/torrents/start'?ts.every(t=>! /^(stopped|paused|checking|error|missing)/i.test(t.state)):endpoint==='/torrents/setForceStart'?ts.every(t=>t.force_start===(String(params.value)==='true')):endpoint==='/torrents/recheck'?ts.every(t=>/checking|queuedForChecking/i.test(t.state)):false;
   if(proven){console.error(JSON.stringify({status:'qbit-mutation-reconciled',endpoint}));return;}await sleep(100);
  }fail('QBIT_MUTATION_UNCERTAIN');
 }
 async function call(endpoint,params={},mutate=false){if(!(mutate?writable:readable).has(endpoint))fail('QBIT_ENDPOINT_FORBIDDEN');if(!mutate)return read(endpoint,params);
  // Avoid carrying an untested cookie through a long checksum operation.
  if(Date.now()-lastSuccess>60000)await read('/app/version',{});
  try{const r=await request(endpoint,{method:'POST',headers:{Cookie:cookie,Referer:origin,'Content-Type':'application/x-www-form-urlencoded'},body:new URLSearchParams(params)});if(!r.ok){await r.text();fail('QBIT_HTTP_'+r.status);}try{await r.text();}catch(e){throw network(e,endpoint,'POST');}lastSuccess=Date.now();}
  catch(e){if(e.code!=='QBIT_NETWORK_ERROR')throw e;try{return await reconcile(endpoint,params);}catch{fail('QBIT_MUTATION_UNCERTAIN');}}
 }
 async function snapshot(){const ts=await call('/torrents/info',{includeFiles:'true'}),seen=new Set();if(!Array.isArray(ts)||ts.length>10000)fail('INVALID_QBIT_SNAPSHOT');for(const t of ts){const h=String(t.hash||'').toLowerCase();if(!/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(h)||seen.has(h))fail('INVALID_TORRENT_HASH');seen.add(h);if(!Array.isArray(t.files))t.files=await call('/torrents/files',{hash:h});if(!Array.isArray(t.files))fail('INVALID_QBIT_FILES');}return ts;}
 await login();return {call,snapshot,keepAlive:()=>call('/app/version')};
}
module.exports={connect};
