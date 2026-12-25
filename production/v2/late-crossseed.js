'use strict';
// SeedRelay V2 adapter: share the SAME guarded engine as standalone PIM.
// Never starts a second PIM worker; called sequentially under service.py flock.
const fs=require('node:fs');
const path=require('node:path');
const {reconcileLate}=require('../pim/release/shared/late-crossseed');
const {loadPolicy}=require('../pim/release/shared/seed-category');
const {logEvent,safeErrorCode}=require('./logger');

function code(error){
 const raw=error?.code||error?.message||'LATE_UNKNOWN_ERROR';
 return /^[A-Z][A-Z0-9_]{1,100}$/.test(raw)?raw:'LATE_RECONCILE_ERROR';
}
function inputs(env){
 if(!env.SEEDRELAY_CONFIG||!env.PIM_PIN_CONFIG||!env.SEEDRELAY_LATE_STATE ||
    !env.PIM_POST_IMPORT_CATEGORIES_FILE||!env.PIM_QBIT_CONFIG)throw Error('LATE_ENV_REQUIRED');
 const config=JSON.parse(fs.readFileSync(env.SEEDRELAY_CONFIG,'utf8'));
 const x=config.late_crossseed;
 if(!config.pim_enabled||!x?.enabled)throw Error('LATE_DISABLED');
 const policy=loadPolicy(env.PIM_POST_IMPORT_CATEGORIES_FILE);
 if(!policy?.enabled)throw Error('LATE_POLICY_UNAVAILABLE');
 return {
  settings:{schema:1,enabled:x.enabled,dryRun:x.dry_run,
   intervalMinutes:x.interval_minutes,maxChangesPerRun:x.max_changes_per_run,
   minAgeSeconds:x.min_age_seconds},
  pinConfig:JSON.parse(fs.readFileSync(env.PIM_PIN_CONFIG,'utf8')),
  policy,
  stateRoot:path.join(env.SEEDRELAY_LATE_STATE,'pim')
 };
}
async function run(env=process.env,reconcile=reconcileLate){
 // A single canonical caller owns both the lock and the qBit config.
 // Explicitly inject dependencies rather than relying on PIM host mount paths.
 const args=inputs(env);
 return reconcile(args);
}
if(require.main===module){
 run().then(result=>{
  // Parent checks this receipt and exit code. The user-controllable filenames
  // came from the supervisor, never from a torrent or LLM.
  fs.writeFileSync(process.env.SEEDRELAY_LATE_RESULT,JSON.stringify(result),{mode:0o600,flag:'wx'});
 }).catch(error=>{logEvent('late-crossseed','late_reconcile_failed',{error:safeErrorCode(error)},'ERROR');process.exitCode=2});
}
module.exports={run,inputs};
