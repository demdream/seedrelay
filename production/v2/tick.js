'use strict';
// Exactly one existing PIM job. The supervisor holds the common flock for the
// lifetime of this child; inheritance keeps it held even if PID 1 crashes.
const fs=require('node:fs'),path=require('node:path');
const {Queue}=require('../pim/release/worker/queue');
const {execute}=require('../pim/release/worker/engine');
const {logEvent,safeErrorCode}=require('./logger');
async function runTick(root, state, options={}) {
  const q=new Queue(root);q.reconcile();
  if(options.ingestOnly)return {status:'INGESTED'};
  const selected=performance.now();
  const job=q.next();if(!job)return {status:'IDLE'};
  process.env.MIGRATOR_BASE=path.join(state,'pim',job.app);
  fs.mkdirSync(process.env.MIGRATOR_BASE,{recursive:true});
  const claim=q.claim(job),selectionMs=performance.now()-selected;
  const correlationId=String(claim.id||'').slice(0,16);
  const txId=String(claim.txId||'').slice(0,16);
  const attempts=(job.attempts||0)+1;
  const retries=Math.max(0,attempts-1);
  logEvent('pim','pim_job_start',{
    app:job.app,
    correlation_id:correlationId,
    tx_id:txId,
    batch_size:Array.isArray(claim.batch)?claim.batch.length:0,
    attempt:attempts
  },'INFO');
  const started=performance.now();
  const origConsoleLog=console.log;
  const origConsoleError=console.error;
  // Suppress raw core console.log (which includes title/source/target/pin) and
  // re-emit only sanitized structured events without touching frozen pim/release.
  console.log=(...args)=>{
    if(args.length===1&&typeof args[0]==='string'){
      try{
        const parsed=JSON.parse(args[0]);
        if(parsed&&typeof parsed==='object'&&(parsed.status==='comparing-content'||parsed.status==='migration-done')){
          logEvent('pim',parsed.status==='comparing-content'?'pim_comparing_content':'pim_migration_done',{
            app:parsed.app,
            correlation_id:correlationId,
            torrents:parsed.torrents
          },'DEBUG');
          return;
        }
      }catch{}
    }
  };
  console.error=(...args)=>{
    if(args.length===1&&typeof args[0]==='string'){
      try{
        const parsed=JSON.parse(args[0]);
        if(parsed&&parsed.status==='post-import-category-review'){
          logEvent('pim','post_import_category_review',{
            app:parsed.app,
            correlation_id:correlationId,
            code:safeErrorCode(parsed.code)
          },'WARN');
          return;
        }
      }catch{}
    }
    logEvent('pim','pim_core_error',{correlation_id:correlationId,error:safeErrorCode(args[0])},'ERROR');
  };
  let result;
  try{
    result=await (options.execute||execute)(claim,root);
  }finally{
    console.log=origConsoleLog;
    console.error=origConsoleError;
  }
  const durationMs=Math.round(performance.now()-started);
  const errCode=result.code?safeErrorCode(result.code):null;
  const endLevel=result.status==='FATAL'?'ERROR':result.status==='BLOCKED'?'WARN':'INFO';
  logEvent('pim','pim_job_end',{
    app:job.app,
    correlation_id:correlationId,
    tx_id:txId,
    status:result.status,
    duration_ms:durationMs,
    attempts,
    retries,
    errors:errCode?{[errCode]:1}:{},
    error_count:errCode?1:0
  },endLevel);
  fs.appendFileSync(path.join(root,'logs','worker.jsonl'),JSON.stringify({
    time:new Date().toISOString(),job:job.id,result,selectionMs
  })+'\n',{mode:0o660});
  // Match production: preserve RUNNING, batch and txId on uncertain outcome.
  // Queue.finish() treats FATAL like BLOCKED and would orphan the transaction.
  if(result.status!=='FATAL')q.finish(job,result);
  return result;
}
if(require.main===module)runTick(process.env.PIM_QUEUE,process.env.SEEDRELAY_STATE,{
  ingestOnly:process.argv.includes('--ingest-only')
}).then(result=>{
  fs.writeFileSync(process.env.PIM_RESULT,JSON.stringify(result),{mode:0o600,flag:'wx'});
  if(result.status==='FATAL')process.exitCode=2;
}).catch((err)=>{logEvent('pim','pim_tick_failed',{error:safeErrorCode(err)},'ERROR');process.exitCode=2;});
module.exports={runTick};