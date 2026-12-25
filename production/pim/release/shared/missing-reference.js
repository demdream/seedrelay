'use strict';
// A missing legacy media pin is an explicit incident, not an unreadable file
// that could presently alias the selected download. Only this narrow case can
// be excluded from a selected-source group; all other resolution failures block.
const fs=require('node:fs'),path=require('node:path');const {config,inside,absolute}=require('./pin-policy');
function unrelatedMissingLegacyPin(start,source){
 try{
  const c=config(),seen=new Set();let p=start;
  for(let n=0;n<32;n++){
   absolute(p);if(seen.has(p))return false;seen.add(p);
   try{if(!fs.lstatSync(p).isSymbolicLink())return false;const raw=fs.readlinkSync(p);p=path.posix.isAbsolute(raw)?raw:path.posix.resolve(path.posix.dirname(p),raw);}
   catch(e){
    if(e.code!=='ENOENT'||!c.mediaRoots.some(r=>inside(p,r))||fs.realpathSync(path.dirname(p))!==path.dirname(p))return false;
    const match=/^\.pim-seed-([a-f0-9]{24})\.keep$/.exec(path.basename(p));if(!match)return false;
    const matches=[];
    for(const root of c.guardRootsPim||[]){const f=path.join(root,match[1]+'.json');try{const g=JSON.parse(fs.readFileSync(f));if(g.pin===p&&g.status==='ready'&&g.identity)matches.push(g);}catch(err){if(err.code!=='ENOENT')return false;}}
    if(matches.length!==1)return false;
    const i=matches[0].identity;return typeof i.device==='string'&&typeof i.inode==='string'&&(i.device!==source.device||i.inode!==source.inode);
   }
  }
 }catch{return false;}
 return false;
}
module.exports={unrelatedMissingLegacyPin};
