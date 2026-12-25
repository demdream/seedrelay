'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),os=require('node:os');
const {verify}=require('../../pim/release/shared/storage-capability');
const {setup,unchanged}=require('../../pim/tests/support');
function contract(f) {
  delete f.config.probe;
  f.config.mountContract={version:1,arrCannotAccessPinDirectories:true,qbitPinsReadOnlyAtSamePaths:true,completeReferenceRoots:true};f.saveConfig();
}
test('local contract exercises real PIM migration, pin survives library unlink',async t=>{
  const f=setup(t);contract(f);
  const tx=await f.run();assert.equal(tx.phase,'done');
  assert.equal(fs.statSync(f.target).ino,fs.statSync(tx.pin).ino);
  fs.unlinkSync(f.target);assert.deepEqual(fs.readFileSync(f.source),f.bytes);
});
test('contract is explicit and missing assertions block',async t=>{
  const f=setup(t);contract(f);f.config.mountContract.completeReferenceRoots=false;f.saveConfig();
  await assert.rejects(f.run(),/MOUNT_CONTRACT/);unchanged(f);
});
test('capability probe EXDEV leaves media and downloads unchanged',async t=>{
  const f=setup(t);contract(f);const original=fs.linkSync;
  fs.linkSync=(source,dest)=>{if(path.basename(source).startsWith('.seedrelay-capability-'))throw Object.assign(Error('EXDEV'),{code:'EXDEV'});return original(source,dest);};
  try {await assert.rejects(f.run(),/EXDEV/);} finally {fs.linkSync=original;}
  unchanged(f);assert.deepEqual(fs.readdirSync(f.pins),[]);
  assert.equal(fs.readdirSync(path.dirname(f.target)).some(n=>n.startsWith('.seedrelay-capability-')),false);
});
test('native ambiguity still rejects under administrator contract',async t=>{
  const f=setup(t);contract(f);f.config.stores[0].backends.push({...f.config.stores[0].backends[0]});f.saveConfig();
  await assert.rejects(f.run(),/PHYSICAL_SOURCE_NOT_UNIQUE/);unchanged(f);
});
test('capability rejects real cross-filesystem and validates same-domain', t=>{
  const root=fs.mkdtempSync(path.join(os.tmpdir(),'v2-domain-'));t.after(()=>fs.rmSync(root,{recursive:true,force:true}));
  const a=path.join(root,'media'),b=path.join(root,'pins');fs.mkdirSync(a);fs.mkdirSync(b);
  assert.equal(verify(a,b).hardlink,true);assert.deepEqual(fs.readdirSync(a),[]);assert.deepEqual(fs.readdirSync(b),[]);
  if(process.platform==='linux'&&fs.existsSync('/dev/shm')&&fs.statSync('/dev/shm').dev!==fs.statSync(a).dev){
    const other=fs.mkdtempSync('/dev/shm/v2-domain-');t.after(()=>fs.rmSync(other,{recursive:true,force:true}));
    assert.throws(()=>verify(a,other),/NATIVE_MOUNT_MISMATCH|EXDEV/);
  }
});
