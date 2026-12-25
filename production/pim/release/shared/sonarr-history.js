'use strict';
const {config} = require('./pin-policy');
function fail(code) {throw Object.assign(new Error(code),{code});}
function sorted(a){return [...a].sort((a,b)=>a-b);}
function equal(a,b){return JSON.stringify(a)===JSON.stringify(b);}
async function completeHistory(arr,downloadId) {
 const records=[],ids=new Set();let total=null;
 for(let page=1;page<=40;page++){
  const r=await arr('history',{page,pageSize:250,sortKey:'date',sortDirection:'ascending',downloadId});
  if(!r||!Number.isSafeInteger(r.totalRecords)||r.totalRecords<0||!Array.isArray(r.records)||r.records.length>250)fail('HISTORY_MALFORMED');
  if(total===null)total=r.totalRecords;
  if(total!==r.totalRecords||total>10000)fail('HISTORY_TRUNCATED_OR_CHANGED');
  for(const x of r.records){if(downloadId&&String(x.downloadId||'').toLowerCase()!==downloadId.toLowerCase())fail('HISTORY_SCOPE_MISMATCH');if(!Number.isSafeInteger(x.id)||ids.has(x.id))fail('HISTORY_DUPLICATE_ID');ids.add(x.id);records.push({id:x.id,eventType:x.eventType,seriesId:x.seriesId,episodeId:x.episodeId,
    downloadId:x.downloadId,date:x.date,data:{fileId:x.episodeFileId??x.data?.episodeFileId??x.data?.fileId??x.data?.FileId,
    droppedPath:x.data?.droppedPath??x.data?.DroppedPath,importedPath:x.data?.importedPath??x.data?.ImportedPath}});}
  if(records.length===total)return records;
  if(!r.records.length||records.length>total)fail('HISTORY_TRUNCATED');
 }
 fail('HISTORY_TRUNCATED');
}
function recordFile(r){return Number(r.episodeFileId ?? r.data?.episodeFileId ?? r.data?.fileId ?? r.data?.FileId);}
function mappedSource(r){
 const p=r.data?.droppedPath ?? r.data?.DroppedPath;
 if(typeof p!=='string'||!p.startsWith('/downloads/')||p.split('/').some(x=>x==='..'||x==='.'))fail('HISTORY_SOURCE_MISSING');
 return config().downloadsRoot+p.slice('/downloads'.length);
}
async function observe(queued,arr){
 const series=[...new Set(queued.map(q=>q.event.entityId))];
 if(series.length!==1)fail('MULTIPLE_SERIES');
 const episodes=await arr('episode',{seriesId:series[0]});
 if(!Array.isArray(episodes)||episodes.some(e=>!Number.isSafeInteger(e.id))||new Set(episodes.map(e=>e.id)).size!==episodes.length)fail('ARR_EPISODES_INVALID');
 const requested=new Set(queued.map(q=>q.event.fileId));const files=[];
 for(const id of [...new Set(episodes.filter(e=>e.hasFile&&requested.has(e.episodeFileId)).map(e=>e.episodeFileId))].sort((a,b)=>a-b)){
  const f=await arr('episodefile/'+id);
  if(f.id!==id||f.seriesId!==series[0]||typeof f.path!=='string'||!Number.isSafeInteger(f.size))fail('ARR_CURRENT_INVALID');
  files.push({id:f.id,seriesId:f.seriesId,path:f.path,size:f.size,episodes:sorted(episodes.filter(e=>e.hasFile&&e.episodeFileId===id).map(e=>e.id))});
 }
 const needHistory=queued.some(q=>!files.some(f=>f.id===q.event.fileId));
 const history=needHistory?await completeHistory(arr,queued[0].event.downloadId):[];
 return {files,history};
}
function select(queued,observation){
 const groups=new Map(),selected=[];
 for(const q of queued){const e=q.event;const key=JSON.stringify([e.entityId,e.downloadId.toLowerCase(),e.source]);
  if(!groups.has(key))groups.set(key,[]);groups.get(key).push(q);
 }
 for(const group of groups.values()){
  const current=group.filter(q=>observation.files.some(f=>f.id===q.event.fileId&&f.path===q.event.arrPath));
  if(!current.length||new Set(current.map(q=>q.event.fileId)).size!==1)fail('CURRENT_EVENT_NOT_UNIQUE');
  const winner=current[0],f=observation.files.find(f=>f.id===winner.event.fileId);
  if(group.some(q=>q.event.fileId===f.id&&q.event.arrPath!==f.path))fail('CURRENT_FILE_EVENT_PATH_CONFLICT');
  if(!f.episodes.length)fail('EPISODE_FILE_NOT_CURRENT');
  const old=group.filter(q=>q.event.fileId!==f.id);
  if(old.length){
   const imports=id=>observation.history.filter(r=>r.eventType==='downloadFolderImported'&&r.seriesId===winner.event.entityId&&
    recordFile(r)===id&&String(r.downloadId||'').toLowerCase()===winner.event.downloadId.toLowerCase());
   const cur=imports(f.id);
   const validate=(records,ev)=>{
    if(!equal(sorted(new Set(records.map(r=>r.episodeId))),f.episodes))fail('HISTORY_EPISODE_COVERAGE');
    if(records.some(r=>(r.data?.importedPath ?? r.data?.ImportedPath)!==ev.arrPath||mappedSource(r)!==ev.source||!Number.isFinite(Date.parse(r.date))))fail('HISTORY_PATH_OR_DATE_MISMATCH');
   };
   validate(cur,winner.event);
   for(const q of old){
    const previous=imports(q.event.fileId);validate(previous,q.event);
    for(const episode of f.episodes){
     const a=previous.filter(r=>r.episodeId===episode),b=cur.filter(r=>r.episodeId===episode);
     if(a.length!==1||b.length!==1||Date.parse(a[0].date)>=Date.parse(b[0].date))fail('HISTORY_REPLACEMENT_AMBIGUOUS');
    }
   }
  }
  selected.push(winner);
 }
 if(new Set(selected.map(q=>q.event.source)).size!==selected.length||new Set(selected.map(q=>q.event.target)).size!==selected.length)fail('DUPLICATE_EVENT_SOURCE_OR_TARGET');
 // validateTorrentGroup checks exact paths against all selected video files of one torrent.
 return selected;
}
async function correlate(queued,arr){
 const a=await observe(queued,arr);const selected=select(queued,a);const b=await observe(queued,arr);
 if(!equal(a,b))fail('SONARR_OBSERVATION_RACE');
 return {selected,evidence:queued,observation:a};
}
async function revalidate(proof,arr){
 const now=await observe(proof.evidence,arr);
 if(!equal(now,proof.observation))fail('SONARR_OBSERVATION_RACE');
 select(proof.evidence,now);
}
module.exports={completeHistory,observe,select,correlate,revalidate};
