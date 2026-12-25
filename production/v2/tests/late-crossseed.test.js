'use strict';
const test=require('node:test'),assert=require('node:assert/strict');
const fs=require('node:fs'),os=require('node:os'),path=require('node:path');
const {inputs,run}=require('../late-crossseed');
function fixture(t){
 const root=fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()),'v2-late-'));
 t.after(()=>fs.rmSync(root,{recursive:true,force:true}));
 const cfg=path.join(root,'effective.json'),pins=path.join(root,'pins.json'),policy=path.join(root,'category.json');
 fs.writeFileSync(cfg,JSON.stringify({
  pim_enabled:true,late_crossseed:{
   enabled:true,dry_run:true,interval_minutes:30,max_changes_per_run:1,min_age_seconds:3600}
 }));
 fs.writeFileSync(pins,JSON.stringify({stores:[{root:'/isolated/series',mediaRoot:'/media/tv',
  backends:[{pinRoot:'/disk1/isolated'}]}]}));
 fs.writeFileSync(policy,JSON.stringify({schema:1,enabled:true,rules:{
  sonarr:{source:'series',target:'pim-series-seeding',savePath:'/data/completed/series'},
  radarr:{source:'movies',target:'pim-movies-seeding',savePath:'/data/completed/movies'}
 }}));
 const env={SEEDRELAY_CONFIG:cfg,PIM_PIN_CONFIG:pins,SEEDRELAY_LATE_STATE:root,
  PIM_POST_IMPORT_CATEGORIES_FILE:policy,PIM_QBIT_CONFIG:'/test/config.js'};
 return {env,root,cfg,policy,pins};
}
test('SeedRelay V2 adapter injects validated canonical policy, state and pin config',async t=>{
 const f=fixture(t);
 let called=0;
 const r=await run(f.env,async args=>{
  called++;
  assert.equal(args.stateRoot,path.join(f.root,'pim'));
  assert.equal(args.settings.enabled,true);
  assert.equal(args.settings.dryRun,true);
  assert.equal(args.settings.intervalMinutes,30);
  assert.equal(args.settings.maxChangesPerRun,1);
  assert.equal(args.settings.minAgeSeconds,3600);
  assert.equal(args.policy.rules.sonarr.target,'pim-series-seeding');
  assert.equal(args.pinConfig.stores[0].root,'/isolated/series');
  return {status:'DRY_RUN',eligible:0,changed:0};
 });
 assert.deepEqual(r,{status:'DRY_RUN',eligible:0,changed:0});
 assert.equal(called,1);
});
test('disabled flag or absent policy denies entry before qBit calls',async t=>{
 const f=fixture(t),cfg=JSON.parse(fs.readFileSync(f.cfg));
 cfg.late_crossseed.enabled=false;
 fs.writeFileSync(f.cfg,JSON.stringify(cfg));
 await assert.rejects(run(f.env,()=>assert.fail('called')),/LATE_DISABLED/);
 cfg.late_crossseed.enabled=true;fs.writeFileSync(f.cfg,JSON.stringify(cfg));
 await assert.rejects(run({...f.env,PIM_POST_IMPORT_CATEGORIES_FILE:''},
  ()=>assert.fail('called')),/LATE_ENV_REQUIRED/);
 fs.writeFileSync(f.policy,JSON.stringify({schema:1,enabled:false,rules:{}}));
 await assert.rejects(run(f.env,()=>assert.fail('called')),/LATE_POLICY_UNAVAILABLE/);
});
test('adapter has no duplicate reconciliation implementation',t=>{
 const source=fs.readFileSync(path.resolve(__dirname,'../late-crossseed.js'),'utf8');
 assert.match(source,/require\('\.\.\/pim\/release\/shared\/late-crossseed'\)/);
 assert.doesNotMatch(source,/torrents\/setCategory|setAutoManagement|unlinkSync/);
});
