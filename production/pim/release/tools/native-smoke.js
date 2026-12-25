'use strict';
// Future Unraid acceptance test. Requires a separate QA config and namespaces;
// never calls qbit() or arrClient(). All torrent/Arr state transitions are fake.
const fs=require('node:fs'),path=require('node:path'),crypto=require('node:crypto');
async function run(){
 if(process.env.PIM_SYNTHETIC_ONLY!=='1'||!process.argv.includes('--execute-synthetic'))throw Error('explicit synthetic opt-in required');
 const c=require('../shared/pin-policy').config(),q=c.canary;
 if(!q||![q.source,q.target,process.env.MIGRATOR_BASE].every(p=>typeof p==='string'&&p.includes('/.pim-v33-qa-')))throw Error('dedicated QA paths required');
 if(!c.mediaRoots.some(r=>q.target.startsWith(r+'/'))||!q.source.startsWith(c.downloadsRoot+'/'))throw Error('QA mapping mismatch');
 for(const dir of [path.dirname(q.source),path.dirname(q.target),process.env.MIGRATOR_BASE])if(fs.realpathSync(dir)!==dir||!fs.lstatSync(dir).isDirectory())throw Error('QA directory alias');
 for(const p of [q.source,q.target])if(fs.existsSync(p))throw Error('QA file already exists');
 const bytes=Buffer.from('PIM V3.3 synthetic acceptance\n'.repeat(256));
 fs.writeFileSync(q.source,bytes,{flag:'wx',mode:0o640});fs.copyFileSync(q.source,q.target,fs.constants.COPYFILE_EXCL);
 const core=require('../runtime/radarr/active-core'),hash='a'.repeat(40);
 const torrent={hash,state:'stalledUP',progress:1,save_path:path.dirname(q.source),files:[{name:path.basename(q.source),index:0,priority:1,progress:1,size:bytes.length}]};
 let checking=0;const api={snapshot:async()=>[structuredClone(torrent)],call:async(endpoint)=>{
  if(endpoint==='/torrents/stop')torrent.state='stoppedUP';
  else if(endpoint==='/torrents/start')torrent.state='stalledUP';
  else if(endpoint==='/torrents/recheck'){if(!fs.readFileSync(q.source).equals(bytes))throw Error('synthetic bytes changed');checking=1;}
  else if(endpoint==='/torrents/info'){if(checking-- >0)return [{...torrent,state:'checkingUP'}];return [{...torrent}];}
  else throw Error('synthetic endpoint not allowed');
 }};
 const event={app:'radarr',source:q.source,target:q.target,downloadId:hash,title:'V33 SYNTHETIC',entityId:0,fileId:0};
 const tx=await core.migrate(event,api,path.join(process.env.MIGRATOR_BASE,'qa-transaction.json'),async()=>({app:'radarr',entityId:0,fileId:0,originalMediaPath:q.target}),{recheckTimeout:2000});
 core.assertStable(tx.targetInfo,q.target);fs.unlinkSync(q.target);
 if(!fs.readFileSync(q.source).equals(bytes))throw Error('seeding proof failed');
 require('../shared/pin-policy').validateIsolatedPin(tx.pin,tx.targetInfo,core.BASE);
 return {status:'passed',realNamespaceAndNativeProof:true,torrentApiSimulated:true,arrApiSimulated:true,
   pin:tx.pin,bytes:bytes.length,sha256:crypto.createHash('sha256').update(bytes).digest('hex'),cleanup:'retained for explicit review'};
}
if(require.main===module)run().then(r=>console.log(JSON.stringify(r,null,2))).catch(e=>{console.error('synthetic acceptance blocked: '+(e.code||e.message));process.exitCode=1;});
module.exports={run};
