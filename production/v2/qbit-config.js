'use strict';
const fs=require('node:fs');
function readSecret(filename){
 if(typeof filename!=='string'||!filename.startsWith('/'))throw Error('SECRET_FILE');
 const flags=fs.constants.O_RDONLY|(fs.constants.O_NOFOLLOW||0)|fs.constants.O_NONBLOCK;
 let fd;
 try{fd=fs.openSync(filename,flags);}catch{throw Error('SECRET_FILE');}
 try{
  const st=fs.fstatSync(fd);
  if(!st.isFile()||st.size>4096)throw Error('SECRET_FILE');
  const buf=Buffer.alloc(4097);
  const n=fs.readSync(fd,buf,0,4097,0);
  if(n>4096)throw Error('SECRET_FILE');
  const value=buf.subarray(0,n).toString('utf8').trim();
  if(!value||value.includes('\n')||value.includes('\r'))throw Error('SECRET_VALUE');
  return value;
 }finally{fs.closeSync(fd);}
}
function loadClient(env=process.env){
 const c=JSON.parse(fs.readFileSync(env.SEEDRELAY_CONFIG,'utf8')).qbit;
 const url=new URL(c.base);
 url.username=encodeURIComponent(c.username);
 url.password=encodeURIComponent(readSecret(c.secretFile));
 return {torrentClients:['qbittorrent:'+url.href]};
}
module.exports=process.env.SEEDRELAY_CONFIG?loadClient():{readSecret,loadClient};
