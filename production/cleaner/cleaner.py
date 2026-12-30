#!/usr/bin/env python3
"""Cleaner 2.0: one sequential process; standard library only.
Live changes require --apply, enabled=true, dry_run=false and a proven window.
"""
import argparse, contextlib, fcntl, hashlib, json, math, os, re, signal, sqlite3
import stat, subprocess, sys, tempfile, time, urllib.request, urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
VERSION='2.0.0-rc1.10-qa.2'
class Block(RuntimeError):pass
def check(ok,msg):
 if not ok:raise Block(msg)
def read(p):
 p=Path(p);check(not p.is_symlink() and p.stat().st_size<64_000_000,'UNSAFE_JSON');return json.loads(p.read_text())
def digest(x):return hashlib.sha256(json.dumps(x,sort_keys=True).encode()).hexdigest()
def durable(p,x):
 p=Path(p);p.parent.mkdir(parents=True,exist_ok=True);tmp=p.with_name(p.name+'.new')
 with open(tmp,'w') as f:os.chmod(tmp,0o600);json.dump(x,f,sort_keys=True);f.flush();os.fsync(f.fileno())
 os.replace(tmp,p);sync_dir(p.parent)
def sync_dir(path):
 fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
 try:os.fsync(fd)
 finally:os.close(fd)
def guard_metadata(st):
 return (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns,st.st_uid,st.st_gid,st.st_mode,st.st_nlink)
def inspect_guard(p,expected_digest,transaction_id):
 p=Path(p)
 try:
  with contextlib.ExitStack() as stack:
   fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK);stack.callback(os.close,fd)
   old=os.fstat(fd)
   check(stat.S_ISREG(old.st_mode) and old.st_nlink==1 and old.st_size<64_000_000,'UNSAFE_GUARD_FILE')
   mode=stat.S_IMODE(old.st_mode)
   check(mode in (0o600,0o640,0o660),'UNSAFE_GUARD_MODE')
   with os.fdopen(fd,'rb',closefd=False) as src:data=json.loads(src.read(64_000_000))
   check(isinstance(data,dict),'INVALID_GUARD_JSON')
   check(guard_metadata(os.fstat(fd))==guard_metadata(old)==guard_metadata(p.lstat()),'GUARD_CHANGED')
  if data.get('retiredBy')==transaction_id:
   check(data.get('status')=='retired','GUARD_RETIRE_STATE')
   return old,data,True
  check(data.get('status')=='ready' and digest(data)==expected_digest,'GUARD_CHANGED')
  check(os.geteuid()==0 or (old.st_uid==os.geteuid() and old.st_gid in {os.getegid(),*os.getgroups()}),'GUARD_OWNER_UNSUPPORTED')
  return old,data,False
 except (OSError,ValueError,TypeError) as e:raise Block('GUARD_READ_FAILED') from e
@contextlib.contextmanager
def guard_temp(p,old):
 # Probe and commit use the same parent and metadata operation. No shared journals.
 import tempfile
 with contextlib.ExitStack() as stack:
  try:
   fd,tmp=tempfile.mkstemp(prefix='.'+p.name+'.retire-',dir=p.parent)
   stack.callback(lambda:os.unlink(tmp) if os.path.lexists(tmp) else None)
   stack.callback(os.close,fd)
   st=os.fstat(fd)
   if (st.st_uid,st.st_gid)!=(old.st_uid,old.st_gid):os.fchown(fd,old.st_uid,old.st_gid)
   mode=stat.S_IMODE(old.st_mode);os.fchmod(fd,mode)
   st=os.fstat(fd)
   check((st.st_uid,st.st_gid,stat.S_IMODE(st.st_mode))==(old.st_uid,old.st_gid,mode),'GUARD_PERMISSIONS_CHANGED')
   yield fd,tmp
  except OSError as e:raise Block('GUARD_WRITE_FAILED') from e
def pin_guard_issues(node,hashes):
 aliases=[a for a in node.get('aliases',[]) if a.get('role')=='pin' and Path(a['path']).name.startswith('.pim-seed-')]
 guards=node.get('guards',[])
 structured=[gr for gr in guards if isinstance(gr.get('data'),dict) and ('nativePin' in gr['data'] or 'id' in gr['data'])]
 if not aliases and not structured:return []
 issues=[]
 pin_paths={a['path'] for a in aliases}
 media_entries=node.get('media',[])
 for a in aliases:
  name=Path(a['path']).name
  if not re.fullmatch(r'\.pim-seed-[a-f0-9]{24}\.keep',name):
   issues.append('PIN_GUARD_MISSING');continue
  matching=[gr for gr in guards if isinstance(gr.get('data'),dict) and gr['data'].get('nativePin')==a['path']]
  if not matching:
   issues.append('PIN_GUARD_MISSING');continue
  if len(matching)>1:
   issues.append('PIN_GUARD_AMBIGUOUS');continue
  gr=matching[0];g=gr['data']
  if (g.get('status')!='ready' or g.get('storageVersion')!=2 or
      not re.fullmatch(r'[a-f0-9]{24}',str(g.get('id',''))) or
      Path(gr['path']).stem!=g['id'] or
      name!='.pim-seed-'+g['id']+'.keep' or
      not isinstance(g.get('pin'),str) or Path(g['pin']).name!=name or
      g.get('app') not in ('radarr','sonarr') or
      type(g.get('entityId')) is not int or g['entityId']<=0 or
      type(g.get('fileId')) is not int or g['fileId']<=0 or
      (g['app']=='sonarr' and not (isinstance(g.get('episodeIds'),list) and bool(g['episodeIds']) and all(type(eid) is int and eid>0 for eid in g['episodeIds']))) or
      not isinstance(g.get('hashes'),list) or not g['hashes'] or
      not all(isinstance(h,str) and re.fullmatch(r'(?:[a-f0-9]{40}|[a-f0-9]{64})',h) for h in g['hashes'])):
   issues.append('PIN_GUARD_INVALID');continue
  if not hashes or not (set(g['hashes']) & set(hashes)):
   issues.append('PIN_GUARD_INCOMPATIBLE');continue
  if node.get('proof')=='current' and not any(m.get('app')==g['app'] and m.get('file')==g['fileId'] for m in media_entries):
   issues.append('PIN_GUARD_INCOMPATIBLE')
 if len(guards)!=len(pin_paths):
  issues.append('PIN_GUARD_AMBIGUOUS' if len(guards)>len(pin_paths) else 'PIN_GUARD_INCOMPATIBLE')
 elif any(not isinstance(gr.get('data'),dict) or gr['data'].get('nativePin') not in pin_paths for gr in guards):
  issues.append('PIN_GUARD_INCOMPATIBLE')
 return sorted(set(issues))
def preflight_guards(j):
 # Validate every selected guard and pin-guard binding before any torrent DELETE or filesystem unlink.
 # Actual exclusive temp creation verifies parent access and ownership feasibility.
 seen={}
 for group in j['groups']:
  for node in group['nodes']:
   issues=pin_guard_issues(node,group.get('hashes',[]))
   check(not issues,issues[0] if issues else 'PIN_GUARD_INVALID')
   for guard in node['guards']:
    p=Path(guard['path'])
    if str(p) in seen:
     check(seen[str(p)]==guard['hash'],'GUARD_DUPLICATE_CONFLICT');continue
    seen[str(p)]=guard['hash']
    old,_,done=inspect_guard(p,guard['hash'],j['id'])
    if done:continue
    with guard_temp(p,old) as (fd,_):
     os.fsync(fd)
     check(guard_metadata(p.lstat())==guard_metadata(old),'GUARD_CHANGED')
def retire_guard(p,expected_digest,transaction_id):
 p=Path(p)
 old,data,done=inspect_guard(p,expected_digest,transaction_id)
 if done:return
 data['status']='retired';data['retiredBy']=transaction_id;data['retiredAt']=time.time()
 with guard_temp(p,old) as (fd,tmp):
  with os.fdopen(fd,'w',closefd=False) as f:
   json.dump(data,f,sort_keys=True);f.flush();os.fsync(fd)
  check(guard_metadata(p.lstat())==guard_metadata(old),'GUARD_CHANGED')
  os.replace(tmp,p)
  with contextlib.ExitStack() as stack:
   directory=os.open(p.parent,os.O_RDONLY|os.O_DIRECTORY);stack.callback(os.close,directory);os.fsync(directory)
def inside(p,r):return isinstance(p,str) and isinstance(r,str) and bool(r.rstrip('/')) and r.startswith('/') and (p.rstrip('/')==r.rstrip('/') or p.rstrip('/').startswith(r.rstrip('/')+'/'))
def safe(p):
 check(isinstance(p,str) and p.startswith('/') and '..' not in Path(p).parts,'UNSAFE_PATH');return os.path.normpath(p)
def sig(p,follow=False):
 s=os.stat(p,follow_symlinks=follow);return [s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns]
def cmd(args,timeout=30,input=None):
 p=subprocess.run(args,input=input,capture_output=True,timeout=timeout)
 check(p.returncode==0,'COMMAND_FAILED:'+args[0]);return p.stdout

def validate(c):
 required={'enabled','dry_run','schedule','min_ratio','ratio_operator','min_seed_days','seed_days_operator','current','superseded','protect_categories','keep_hashes','max_groups_per_run','orphans','maintenance_timeout','pim_home','state_root','native_roots','containers','qbit_port','scan_entries','scan_seconds','lock_path','autostart_file','other_producers'}
 check(type(c) is dict and set(c)==required,'CONFIG_FIELDS')
 for k in ['enabled','dry_run','orphans']:check(type(c[k]) is bool,'CONFIG_BOOL')
 check(re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',c['schedule']),'CONFIG_SCHEDULE')
 for k in ['min_ratio','min_seed_days']:
  check(type(c[k]) in (int,float) and math.isfinite(c[k]) and c[k]>=0,'CONFIG_THRESHOLD')
 for k in ['ratio_operator','seed_days_operator']:check(c[k] in ('>','>='),'CONFIG_OPERATOR')
 for k in ['maintenance_timeout','qbit_port','scan_entries','scan_seconds']:check(type(c[k]) is int and c[k]>0,'CONFIG_LIMIT')
 check(c['qbit_port']<=65535,'CONFIG_LIMIT')
 check(c['max_groups_per_run'] is None or (type(c['max_groups_per_run']) is int and c['max_groups_per_run']>0),'CONFIG_GROUP_LIMIT')
 for k in ['current','superseded']:
  check(type(c[k]) is dict and not set(c[k])-{'min_ratio','ratio_operator','min_seed_days','seed_days_operator'},'CONFIG_OVERRIDE')
  p={**{x:c[x] for x in ['min_ratio','ratio_operator','min_seed_days','seed_days_operator']},**c[k]}
  check(all(type(p[x]) in (float,int) and math.isfinite(p[x]) and p[x]>=0 for x in ['min_ratio','min_seed_days']),'CONFIG_THRESHOLD')
  check(p['ratio_operator'] in ('>','>=') and p['seed_days_operator'] in ('>','>='),'CONFIG_OPERATOR')
 check(set(c['containers'])=={'pim','qbit','radarr','sonarr','cross_seed'},'CONFIG_CONTAINERS')
 check(len(set(c['containers'].values()))==5 and all(re.fullmatch(r'[a-zA-Z0-9_.-]+',v) for v in c['containers'].values()),'CONFIG_CONTAINER_NAME')
 for k in ['protect_categories','keep_hashes','native_roots','other_producers']:check(type(c[k]) is list and all(type(v) is str and v for v in c[k]),'CONFIG_LIST')
 for h in c['keep_hashes']:check(re.fullmatch(r'(?:[a-f0-9]{40}|[a-f0-9]{64})',h),'CONFIG_HASH')
 for p in [c['pim_home'],c['state_root'],*c['native_roots']]:safe(p)
 return c

def threshold(t,c,kind):
 p={**c,**c.get(kind,{})}
 for value,limit,op in [(t.get('ratio'),p['min_ratio'],p['ratio_operator']),(t.get('seeding_time'),p['min_seed_days']*86400,p['seed_days_operator'])]:
  if type(value) not in (int,float) or not math.isfinite(value):return False
  if not (value>=limit if op=='>=' else value>limit):return False
 return True

def torrent_info(t,endpoint='torrents/info'):
 rows=t.q(endpoint);check(type(rows) is list and len(rows)<=10000,'TORRENT_LIST')
 seen=set()
 for row in rows:
  h=row.get('hash') if isinstance(row,dict) else None
  check(isinstance(h,str) and re.fullmatch(r'(?:[a-f0-9]{40}|[a-f0-9]{64})',h) and h not in seen,'TORRENT_IDENTITY')
  if 'category' in row:check(type(row['category']) is str,'TORRENT_METADATA_INVALID')
  if 'tags' in row:check(type(row['tags']) is str,'TORRENT_METADATA_INVALID')
  if 'save_path' in row:check(type(row['save_path']) is str and bool(row['save_path']),'TORRENT_METADATA_INVALID')
  if 'state' in row:check(type(row['state']) is str and bool(row['state']),'TORRENT_METADATA_INVALID')
  for k in ('progress','ratio','seeding_time'):
   if k in row:check(type(row[k]) in (int,float) and math.isfinite(row[k]),'TORRENT_METADATA_INVALID')
  seen.add(h)
 return rows

class Tower:
 def __init__(self,c,runner=cmd):
  self.c=c;self.command=runner;self.home=Path(c['pim_home']);self.state=Path(c['state_root']);self.pc=read(self.home/'config/pins.json');self.qname=c['containers']['qbit'];self.deadline=None
 def timecheck(self):check(self.deadline is None or time.monotonic()<self.deadline,'MAINTENANCE_TIMEOUT')
 def docker(self,*args,timeout=30):self.timecheck();return self.command(['docker',*args],timeout=timeout)
 def inspect(self,name):return json.loads(self.docker('inspect',name))[0]
 def running(self,name):
  ids=self.docker('ps','-a','--format','{{.Names}}').decode().splitlines()
  return name in ids and self.inspect(name)['State']['Running']
 def q(self,endpoint,data=None,binary=False):
  check(endpoint.startswith(('torrents/','app/')),'API_ENDPOINT')
  if data is not None:
   check(endpoint in ['torrents/stop','torrents/start','torrents/delete'],'API_MUTATION')
   check(re.fullmatch(r'(?:[a-f0-9]{40}|[a-f0-9]{64})',data.get('hashes','')),'API_HASH')
   if endpoint=='torrents/delete':check(data.get('deleteFiles')=='false','API_DELETE_FILES')
  args=['docker','exec']+(['-i'] if data is not None else [])+[self.qname,'curl','--connect-timeout','5','--max-time','20','-fsS']
  payload=None
  if data is not None:args+=['-X','POST','--data-binary','@-'];payload=urllib.parse.urlencode(data).encode()
  args+=['http://127.0.0.1:'+str(self.c['qbit_port'])+'/api/v2/'+endpoint]
  for attempt in range(3 if data is None else 1):
   self.timecheck()
   try:
    raw=self.command(args,timeout=25,input=payload)
    return raw if binary else (None if data is not None else json.loads(raw))
   except (Block,subprocess.SubprocessError,OSError,json.JSONDecodeError):
    if data is not None:raise Block('MUTATION_RESPONSE_UNCERTAIN') from None
    if attempt==2:raise Block('API_READ_FAILED') from None
    time.sleep(.2*(attempt+1))
 def torrents(self):
  ts=torrent_info(self,'torrents/info?includeFiles=true')
  for t in ts:
   h=t['hash']
   if 'files' not in t:t['files']=self.q('torrents/files?hash='+h)
   check(type(t['files']) is list and t['files'],'TORRENT_FILES')
   for f in t['files']:
    check(isinstance(f,dict) and type(f.get('name')) is str and bool(f['name']) and type(f.get('size')) is int and f['size']>=0,'TORRENT_FILES')
   if 'seeding_time' not in t:
    props=self.q('torrents/properties?hash='+h)
    check(isinstance(props,dict),'TORRENT_METADATA_INVALID')
    t['seeding_time']=props.get('seeding_time')
   check(type(t.get('save_path')) is str and bool(t['save_path']) and type(t.get('state')) is str and bool(t['state']),'TORRENT_METADATA_INVALID')
   check(all(type(t.get(k)) in (int,float) and math.isfinite(t[k]) for k in ('progress','ratio','seeding_time')),'TORRENT_METADATA_INVALID')
  return ts
 def mutation(self,endpoint,h):
  uncertain=False
  try:self.q(endpoint,{'hashes':h,**({'deleteFiles':'false'} if endpoint.endswith('delete') else {})})
  except Block:uncertain=True
  for _ in range(5):
   t=next((x for x in torrent_info(self) if x['hash']==h),None)
   if endpoint.endswith('delete') and t is None:return
   if endpoint.endswith('stop') and t and t['state'] in ('stoppedUP','pausedUP') and t.get('upspeed')==0:return
   if endpoint.endswith('start') and t and t['state'] in ('stalledUP','uploading','queuedUP','forcedUP'):return
   time.sleep(.3)
  raise Block('MUTATION_UNRECONCILED' if uncertain else 'MUTATION_NOT_CONFIRMED')
 def health(self):
  deadline=time.monotonic()+60
  while True:
   try:
    self.q('app/preferences')
    for app in ['radarr','sonarr']:
     conn=self.pc['arrConnections'][app];key=ET.parse(conn['xml']).findtext('ApiKey');check(key,'ARR_API_KEY')
     req=urllib.request.Request(conn['base']+'/api/v3/system/status',headers={'X-Api-Key':key})
     with urllib.request.urlopen(req,timeout=5) as response:check(json.load(response).get('version'),'ARR_NOT_READY')
    return
   except Exception:
    check(time.monotonic()<deadline,'SERVICE_API_NOT_READY');time.sleep(.5)
 def maps(self,name):return [(m['Destination'],m['Source']) for m in self.inspect(name)['Mounts'] if m['Type']=='bind']
 def translate(self,p,maps):
  p=safe(p);matches=[(a,b) for a,b in maps if inside(p,a)];check(matches,'UNMAPPED_PATH')
  n=max(len(a) for a,b in matches);best=[(a,b) for a,b in matches if len(a)==n];check(len(best)==1,'AMBIGUOUS_MAPPING');a,b=best[0];return safe(b+p[len(a):])
 def native(self,p):
  p=safe(p)
  if inside(p,'/mnt/user'):
   rel=p[len('/mnt/user/'):];matches=[str(Path(r)/rel) for r in self.c['native_roots'] if os.path.lexists(Path(r)/rel)]
   check(len(matches)==1,'NATIVE_LOCATION_MISSING_OR_DUPLICATED');return matches[0]
  check(any(inside(p,r) for r in self.c['native_roots']),'OUTSIDE_NATIVE_ROOTS');return p
 def immediate_target(self,link_path,raw,maps):
  target=self.translate(raw,maps) if raw.startswith('/') and not raw.startswith('/mnt/') else (raw if raw.startswith('/') else str(Path(link_path).parent/raw))
  return self.native(target)
 def resolve(self,p,maps):
  seen=set()
  for _ in range(40):
   p=self.native(p);check(p not in seen,'SYMLINK_CYCLE');seen.add(p);parts=Path(p).parts;cur=Path(parts[0]);changed=False
   for i,part in enumerate(parts[1:],1):
    cur/=part
    if cur.is_symlink():
     raw=os.readlink(cur)
     target=self.translate(raw,maps) if raw.startswith('/') and not raw.startswith('/mnt/') else (raw if raw.startswith('/') else str(cur.parent/raw))
     p=str(Path(target).joinpath(*parts[i+1:]));changed=True;break
   if not changed:
    check(stat.S_ISREG(os.stat(p).st_mode),'NOT_REGULAR');return p
  raise Block('SYMLINK_DEPTH')
 def databases(self):
  out={};maps={}
  for app in ['radarr','sonarr']:
   pairs=self.maps(self.c['containers'][app]);maps[app]=pairs
   xml=self.pc['arrConnections'][app]['xml'];db=Path(xml).parent/(app+'.db')
   con=sqlite3.connect('file:'+str(db)+'?mode=ro',uri=True);con.execute('PRAGMA query_only=ON');con.execute('BEGIN')
   try:
    if app=='radarr':rows=con.execute('SELECT m.Id,m.MovieFileId,m.Path,f.RelativePath,f.Size FROM Movies m JOIN MovieFiles f ON f.Id=m.MovieFileId').fetchall()
    else:rows=con.execute('SELECT e.Id,e.EpisodeFileId,s.Path,f.RelativePath,f.Size FROM Episodes e JOIN EpisodeFiles f ON f.Id=e.EpisodeFileId JOIN Series s ON s.Id=e.SeriesId WHERE e.EpisodeFileId>0').fetchall()
    out[app]=[{'entity':i,'file':fid,'path':self.translate(str(Path(base)/relative),pairs),'size':size} for i,fid,base,relative,size in rows]
   finally:con.rollback();con.close()
  return out,maps
 def scan_roots(self):
  # Host Cleaner retains its historical /mnt/user semantics.
  logical=[self.pc['downloadsHostRoot'],*self.pc['mediaRoots'],*[s['hostRoot'] for s in self.pc['stores']]]
  roots=[]
  for l in logical:
   check(inside(l,'/mnt/user'),'SCAN_ROOT_NOT_USER_SHARE')
   for n in self.c['native_roots']:
    r=str(Path(n)/l[len('/mnt/user/'):])
    if os.path.isdir(r):roots.append((r,l))
  return roots
 def alias_role(self,logical_root,name):
  return 'download' if inside(logical_root,self.pc['downloadsHostRoot']) else ('pin' if name.startswith('.pim-seed-') and name.endswith('.keep') else 'media')
 def download_roots(self):
  return [str(Path(base)/self.pc['downloadsHostRoot'][len('/mnt/user/'):]) for base in self.c['native_roots']]
 def missing_target(self,raw):
  return raw if raw.startswith('/mnt/user/') else None
 def missing_native_candidates(self,target):
  if not target or not target.startswith('/mnt/user/') or '..' in Path(target).parts:return []
  return [str(Path(base)/target[len('/mnt/user/'):]) for base in self.c['native_roots']]
 def scan(self):
  start=time.monotonic();qmaps=self.maps(self.qname);db,_=self.databases();nodes={};paths={};links=[];errors=[];count=0
  roots=self.scan_roots()
  for root,logical_root in roots:
   def onerror(e):raise Block('SCAN_IO_ERROR') from e
   for parent,dirs,files in os.walk(root,followlinks=False,onerror=onerror):
    for name in dirs+files:
     p=str(Path(parent)/name);count+=1;check(count<=self.c['scan_entries'] and time.monotonic()-start<self.c['scan_seconds'],'SCAN_LIMIT')
     s=os.lstat(p)
     if stat.S_ISLNK(s.st_mode):links.append({'path':p,'raw':os.readlink(p),'signature':sig(p)});continue
     if not stat.S_ISREG(s.st_mode):continue
     k=str(s.st_dev)+':'+str(s.st_ino);paths[p]=k
     node=nodes.setdefault(k,{'key':k,'signature':sig(p),'size':s.st_size,'allocated':s.st_blocks*512,'nlink':s.st_nlink,'aliases':[],'links':[],'guards':[],'media':[],'hashes':[],'proof':'unknown','pool':next(n for n in self.c['native_roots'] if inside(p,n))})
     role=self.alias_role(logical_root,name)
     node['aliases'].append({'path':p,'role':role,'signature':sig(p)})
  for l in links:
   try:
    target=self.resolve(l['path'],qmaps);key=paths.get(target);check(key is not None,'LINK_OUTSIDE_SCAN')
    imm=self.immediate_target(l['path'],l['raw'],qmaps) if hasattr(self,'immediate_target') else target
    l['chained']=imm!=target or os.path.islink(imm)
    nodes[key]['links'].append(l)
   except (Block,OSError):errors.append({'path':l['path'],'reason':'UNRESOLVED_LINK'})
  for app,rows in db.items():
   for row in rows:
    try:
     p=self.resolve(row['path'],qmaps);check(self.native(row['path'])==p and not Path(p).is_symlink(),'ARR_SYMLINK_UNSUPPORTED');k=paths[p];check(nodes[k]['size']==row['size'],'ARR_SIZE');nodes[k]['media'].append({'app':app,**row,'native':p});nodes[k]['proof']='current'
    except (Block,OSError,KeyError):errors.append({'path':row['path'],'reason':'ARR_FILE_UNRESOLVED'})
  # Exact guard identity bridges shfs and native XFS; all episode replacements required.
  store_roots=[safe(s['hostRoot'] if s.get('hostRoot') else s['root']) for s in self.pc.get('stores',[]) if s.get('hostRoot') or s.get('root')]
  for gr in self.pc['guardRoots']:
   for gp in Path(gr).glob('*.json'):
    try:
     gp_before=guard_metadata(gp.lstat())
     g=read(gp)
     check(isinstance(g,dict),'INVALID_GUARD_JSON')
     if g.get('status')!='ready':continue
     check(re.fullmatch(r'[a-f0-9]{24}',gp.stem) is not None and g.get('id')==gp.stem,'GUARD_ID_MISMATCH')
     check(g.get('storageVersion')==2,'GUARD_LEGACY_UNSUPPORTED')
     check(g.get('app') in ('radarr','sonarr'),'GUARD_APP_INVALID')
     check(type(g.get('entityId')) is int and g['entityId']>0 and type(g.get('fileId')) is int and g['fileId']>0,'GUARD_IDS_INVALID')
     if g['app']=='sonarr':
      check(isinstance(g.get('episodeIds'),list) and bool(g['episodeIds']) and all(type(eid) is int and eid>0 for eid in g['episodeIds']),'GUARD_EPISODES_INVALID')
     check(isinstance(g.get('hashes'),list) and bool(g['hashes']) and all(isinstance(h,str) and re.fullmatch(r'(?:[a-f0-9]{40}|[a-f0-9]{64})',h) for h in g['hashes']),'GUARD_HASHES_INVALID')
     native_pin_raw=g.get('nativePin');native_id_raw=g.get('nativeIdentity')
     check(isinstance(native_pin_raw,str) and bool(native_pin_raw) and isinstance(native_id_raw,str) and bool(native_id_raw),'GUARD_NATIVE_PROOF_MISSING')
     native_pin=safe(native_pin_raw)
     check(Path(native_pin).name=='.pim-seed-'+g['id']+'.keep','GUARD_PIN_NAME_MISMATCH')
     check(isinstance(g.get('pin'),str) and Path(g['pin']).name==Path(native_pin).name,'GUARD_PIN_NAME_MISMATCH')
     check(any(inside(native_pin,r) for r in self.c['native_roots']),'GUARD_NATIVE_OUTSIDE_ROOTS')
     native_parts=native_id_raw.split(':')
     check(len(native_parts)==4 and all(part.isdigit() for part in native_parts),'GUARD_NATIVE_IDENTITY_FORMAT')
     expected_native=[int(part) for part in native_parts]
     i=g['identity'];check(isinstance(i,dict),'GUARD_IDENTITY_FORMAT')
     expected_logical=[]
     for x in ['device','inode','size','mtimeNs']:
      v=i[x];check(type(v) is not bool and str(v).isdigit(),'GUARD_IDENTITY_FORMAT');expected_logical.append(int(v))
     logical=self.translate(g['pin'],qmaps)
     if store_roots:
      matching_stores=[sr for sr in store_roots if inside(logical,sr)]
      check(len(matching_stores)==1,'GUARD_LOGICAL_OUTSIDE_STORES')
      logical_root=matching_stores[0]
     else:
      logical_root='/mnt/user' if inside(logical,'/mnt/user') else None
     p=self.resolve(logical,qmaps)
     check(p==native_pin,'GUARD_NATIVE_PATH_MISMATCH')
     k=paths[p];node=nodes[k]
     ns=os.lstat(native_pin)
     check(stat.S_ISREG(ns.st_mode) and ns.st_nlink>=1,'GUARD_NATIVE_NOT_REGULAR')
     native_sig=[ns.st_dev,ns.st_ino,ns.st_size,ns.st_mtime_ns]
     check(native_sig==expected_native,'GUARD_NATIVE_IDENTITY')
     check(native_sig==node['signature'],'GUARD_CONCURRENT_CHANGE')
     ls=os.lstat(logical)
     logical_sig=[ls.st_dev,ls.st_ino,ls.st_size,ls.st_mtime_ns]
     check(logical_sig[1:]==expected_logical[1:],'GUARD_IDENTITY')
     if logical_sig[0]!=expected_logical[0]:
      check(logical!=native_pin,'GUARD_NATIVE_DEVICE_CHANGED')
      check(stat.S_ISREG(ls.st_mode),'GUARD_LOGICAL_NOT_REGULAR')
      check(logical_sig[2:]==native_sig[2:],'GUARD_LOGICAL_NATIVE_MISMATCH')
      check(logical_root is not None and not os.path.islink(logical_root) and os.lstat(logical_root).st_dev==ls.st_dev,'GUARD_LOGICAL_MOUNT_MISMATCH')
     ns_after=os.lstat(native_pin);ls_after=os.lstat(logical)
     check([ns_after.st_dev,ns_after.st_ino,ns_after.st_size,ns_after.st_mtime_ns]==native_sig,'GUARD_CONCURRENT_CHANGE')
     check([ls_after.st_dev,ls_after.st_ino,ls_after.st_size,ls_after.st_mtime_ns]==logical_sig,'GUARD_CONCURRENT_CHANGE')
     check(guard_metadata(gp.lstat())==gp_before,'GUARD_CONCURRENT_CHANGE')
     node['guards'].append({'path':str(gp),'hash':digest(g),'data':g})
     ids=g['episodeIds'] if g['app']=='sonarr' else [g['entityId']]
     replacements=[r for r in db[g['app']] if r['entity'] in ids]
     if node['proof']!='current' and ids and len(replacements)==len(ids) and all(r['file']!=g['fileId'] for r in replacements):node['proof']='superseded'
    except (Block,OSError,KeyError,ValueError,TypeError):errors.append({'path':str(gp),'reason':'GUARD_UNRESOLVED'})
  # Historical orphan records are proofs, never infer orphanhood from mere absence.
  for rp in (self.home/'state/orphans-v3.2').glob('*.json'):
   r=read(rp)
   if r.get('status')!='SUPERSEDED' or r.get('phase')!='COMMITTED':continue
   try:
    for e in r['events']:
     p=self.native(e['source']);k=paths[p];i=e['sourceIdentity'];check(sig(e['source'])==[i[x] for x in ['dev','ino','size','mtime_ns']],'ORPHAN_IDENTITY')
     check(not os.path.lexists(e['oldTarget']),'OLD_TARGET_PRESENT')
     for repl in e['replacements']:
      check(any(x['entity']==repl['entityId'] and x['file']==repl['newFileId'] and x['path']==repl['newPath'] for x in db[r['app']]),'REPLACEMENT_CHANGED')
     check(e['replacements'],'REPLACEMENT_MISSING')
     if nodes[k]['proof']!='current':nodes[k]['proof']='superseded'
   except (Block,OSError,KeyError):continue
  ts=self.torrents();owners={};direct_links={}
  for t in ts:
   ks=set()
   for f in t['files']:
    try:
     name=f['name'];check(not name.startswith('/') and '..' not in Path(name).parts,'FILE_PATH');p=self.resolve(self.translate(str(Path(t['save_path'])/name),qmaps),qmaps);k=paths[p];check(nodes[k]['size']==f['size'],'TORRENT_SIZE');ks.add(k)
     direct=self.native(self.translate(str(Path(t['save_path'])/name),qmaps));direct_links.setdefault(direct,set()).add(t['hash'])
    except (Block,OSError,KeyError):errors.append({'hash':t['hash'],'reason':'TORRENT_FILE_UNRESOLVED'})
   owners[t['hash']]=sorted(ks)
   for k in ks:nodes[k]['hashes'].append(t['hash'])
  for n in nodes.values():
   protected={entry['native'] for entry in n['media']}
   for alias in n['aliases']:
    if alias['path'] in protected:alias['role']='media'
   n['aliases']=sorted({a['path']:a for a in n['aliases']}.values(),key=lambda a:a['path'])
   for link in n['links']:
    roots=self.download_roots()
    link['cleanup_proven']=any(inside(link['path'],r) for r in roots) and bool(direct_links.get(link['path']))
    link['owners']=sorted(direct_links.get(link['path'],set()))
   n['links']=sorted({a['path']:a for a in n['links']}.values(),key=lambda a:a['path'])
  # Scope only a proven absent terminal, never an unreadable/escaping/cyclic link.
  guard_index={}
  for root in self.pc['guardRoots']:
   for gp in Path(root).glob('*.json'):
    try:g=read(gp)
    except (Block,OSError,ValueError,TypeError):continue
    if not isinstance(g,dict):continue
    pin=g.get('pin','')
    if not isinstance(pin,str):continue
    for store in self.pc['stores']:
     if inside(pin,store['root']):pin=store['hostRoot'].rstrip('/')+pin[len(store['root'].rstrip('/')):] ;break
    guard_index[str(gp)]=(pin,g)
  for error in errors:
   target=None;guard=None
   if error['reason']=='GUARD_UNRESOLVED':target,guard=guard_index.get(error['path'],(None,None))
   elif error['reason']=='UNRESOLVED_LINK':
    target=self.missing_target(os.readlink(error['path']))
   native=self.missing_native_candidates(target)
   if not native or os.path.lexists(target):continue
   if any(p.is_symlink() for path in [target,*native] for p in Path(path).parents):continue
   if any(os.path.lexists(p) for p in native):continue
   related=[g for pin,g in guard_index.values() if pin==target]
   error.update(scope='proven_missing_terminal',target=target,hashes=sorted({h for g in related for h in g.get('hashes',[])}),entities=[[g.get('app'),g.get('entityId')] for g in related])
  return {'nodes':nodes,'torrents':ts,'owners':owners,'errors':errors,'db':db,'entries':count}

def torrent_reasons(t,c,proof):
 reasons=[]
 cat=t.get('category');tags=t.get('tags')
 if ('category' in t and type(cat) is not str) or ('tags' in t and type(tags) is not str):reasons.append('TORRENT_METADATA_INVALID')
 elif t['hash'] in c['keep_hashes'] or cat in c['protect_categories'] or (tags is not None and {'keep','pim-keep'} & {x.strip() for x in tags.split(',')}):reasons.append('EXCLUDED')
 if not threshold(t,c,proof):reasons.append('RETENTION')
 if t.get('progress')!=1 or t.get('state') not in ('stalledUP','uploading','stoppedUP','pausedUP','queuedUP','forcedUP'):reasons.append('TORRENT_NOT_STABLE')
 return reasons

def plans(s,c):
 ts={t['hash']:t for t in s['torrents']};remaining=set(ts);groups=[]
 while remaining:
  hs={min(remaining)};ks=set()
  while True:
   more=set().union(*(set(s['owners'][h]) for h in hs));new={h for h,keys in s['owners'].items() if more.intersection(keys)}
   if more<=ks and new<=hs:break
   ks|=more;hs|=new
  remaining-=hs;groups.append((sorted(hs),sorted(ks)))
 if c['orphans']:
  groups += [([],[k]) for k,n in s['nodes'].items() if not n['hashes'] and n['proof']=='superseded']
 out=[]
 for hs,ks in groups:
  reasons=[];nodes=[s['nodes'][k] for k in ks]
  if not ks:reasons.append('NO_FILE_PROOF')
  if not hs and any(n['guards'] or n['links'] for n in nodes):reasons.append('ORPHAN_REFERENCES_PRESENT')
  for error in s['errors']:
   scoped=error.get('scope')=='proven_missing_terminal'
   affected=bool(set(error.get('hashes',[])) & set(hs))
   entities={(g['data'].get('app'),g['data'].get('entityId')) for n in nodes for g in n['guards']}
   affected=affected or bool(entities & {tuple(e) for e in error.get('entities',[])})
   if not scoped or affected:reasons.append('REFERENCE_GRAPH_INCOMPLETE')
  for n in nodes:
   if any(x.get('chained') for x in n['links']):reasons.append('SYMLINK_CHAIN_UNSUPPORTED')
   if any(not x.get('cleanup_proven') or not set(x.get('owners',[])).issubset(hs) for x in n['links']):reasons.append('PROTECTED_SYMLINK_REFERENCE')
   if n['proof'] not in ('current','superseded'):reasons.append('PROOF_UNKNOWN')
   if n['nlink']!=len(n['aliases']):reasons.append('HARDLINK_ALIAS_UNKNOWN')
   if n['proof']=='current' and not n['media']:reasons.append('CURRENT_MEDIA_UNPROVEN')
   if any(a['role']=='media' and a['path'] not in {m['native'] for m in n['media']} for a in n['aliases']):reasons.append('UNCLASSIFIED_LIBRARY_FILE')
   reasons.extend(pin_guard_issues(n,hs))
   for h in hs:
    t=ts[h]
    reasons.extend(torrent_reasons(t,c,n['proof']))
  out.append({'id':digest([hs,ks]),'hashes':hs,'nodes':nodes,'reasons':sorted(set(reasons)),'torrents':[{'hash':h,'name':ts[h].get('name'),'ratio':ts[h].get('ratio'),'seed_days':ts[h]['seeding_time']/86400 if type(ts[h].get('seeding_time')) in (int,float) and math.isfinite(ts[h]['seeding_time']) else 0} for h in hs]})
 return sorted(out,key=lambda g:g['id'])

def transaction_check(t):
 # A BLOCKED job may be reviewed only when its exact durable bytes, import
 # evidence and nonexistence of a media transaction are proven. Never promote
 # it to DONE; protect its torrents from Cleaner through keep_hashes.
 q=t.home/'queue-v34';check(q.is_dir(),'QUEUE_MISSING');known=set()
 review=t.state/'reviewed-blocked-jobs.json'
 if review.exists():
  data=read(review)
  check(type(data) is dict and set(data)=={'schema','jobs'} and data['schema']==1 and type(data['jobs']) is dict,'PIM_REVIEW_SCHEMA')
  reviewed=data['jobs']
 else:reviewed={}
 for p in (q/'jobs').glob('*.json'):
  raw=p.read_bytes();j=read(p);state=j.get('state')
  if state=='BLOCKED':
   check(j.get('app')=='sonarr' and j.get('reason') in {'ARR_HTTP_404','CURRENT_EVENT_NOT_UNIQUE','MULTIPLE_SOURCE_DIRECTORIES'},'PIM_BLOCKED_UNREVIEWED')
   check(j.get('completed')==[] and type(j.get('attempts')) is int and j['attempts']>0,'PIM_BLOCKED_PARTIAL')
   jobid=j.get('id');record=reviewed.get(jobid)
   check(type(jobid) is str and p.name==jobid+'.json' and type(record) is dict and set(record)=={'sha256','hashes'},'PIM_BLOCKED_UNREVIEWED')
   check(hashlib.sha256(raw).hexdigest()==record['sha256'],'PIM_BLOCKED_CHANGED')
   events=j.get('events')
   check(type(events) is list and bool(events) and events==j.get('batch') and len(set(events))==len(events),'PIM_BLOCKED_EVIDENCE')
   hashes=set()
   for name in events:
    match=re.fullmatch(r'sonarr-([a-f0-9]{64})\.import',name) if type(name) is str else None
    check(match is not None,'PIM_BLOCKED_EVENT_NAME')
    event_file=q/'events'/name
    check(event_file.is_file() and not event_file.is_symlink(),'PIM_BLOCKED_EVENT_MISSING')
    event_bytes=event_file.read_bytes()
    check(hashlib.sha256(event_bytes).hexdigest()==match.group(1),'PIM_BLOCKED_EVENT_CHANGED')
    values=[line.partition(b'=')[2].strip().lower() for line in event_bytes.splitlines() if line.startswith(b'sonarr_download_id=')]
    check(len(values)==1 and re.fullmatch(rb'(?:[a-f0-9]{40}|[a-f0-9]{64})',values[0]) is not None,'PIM_BLOCKED_HASH_INVALID')
    hashes.add(values[0].decode())
   check(sorted(hashes)==record['hashes'] and hashes.issubset(set(t.c['keep_hashes'])),'PIM_BLOCKED_UNPROTECTED')
   txid=j.get('txId')
   check(type(txid) is str and re.fullmatch(r'[a-f0-9]{64}',txid),'PIM_BLOCKED_TXID')
   for folder in (t.home/'runtime'/'sonarr'/'state').glob('transactions*'):
    if folder.is_dir():
     check(not any(txid in x.name for x in folder.rglob('*.json')),'PIM_BLOCKED_HAS_TX')
  else:
   check(state=='DONE','PIM_JOB_UNFINISHED')
  check(type(j.get('events')) is list,'PIM_JOB_EVENTS_INVALID')
  known.update(j['events'])
 check(all(p.name in known for p in (q/'events').glob('*.import')),'NEW_IMPORT_PENDING')
 for pat in ['*/state/transactions*/*.json','*/state/pin-migrations/*.json']:
  for p in (t.home/'runtime').glob(pat):
   j=read(p);check(j.get('phase',j.get('status')) in ('done','committed','rolled-back') and not j.get('rollbackErrors'),'PIM_TRANSACTION_UNFINISHED')

def text_atomic(path,text):
 p=Path(path);tmp=p.with_name(p.name+'.cleaner-new')
 with open(tmp,'w') as f:f.write(text);f.flush();os.fsync(f.fileno())
 os.chmod(tmp,p.stat().st_mode & 0o777 if p.exists() else 0o600);os.replace(tmp,p)
 fd=os.open(p.parent,os.O_RDONLY|os.O_DIRECTORY)
 try:os.fsync(fd)
 finally:os.close(fd)

def wait_stopped(t,name):
 until=time.monotonic()+t.c['maintenance_timeout']
 while t.running(name):
  check(time.monotonic()<until,'SERVICE_STOP_TIMEOUT:'+name);time.sleep(.2)

class Window:
 def __init__(self,t):self.t=t;self.path=t.state/'maintenance.json';self.lock=None;self.record=None
 def save(self):durable(self.path,self.record)
 def fence(self):
  t=self.t;port=str(t.c['qbit_port'])
  for binary in ['iptables','ip6tables']:
   rule=['INPUT','!','-i','lo','-p','tcp','--dport',port,'-m','comment','--comment','cleaner-v2','-j','REJECT']
   try:t.docker('exec',t.qname,binary,'-C',*rule)
   except Block:t.docker('exec',t.qname,binary,'-I','INPUT','1',*rule[1:])
   t.docker('exec',t.qname,binary,'-C',*rule)
  prefs=t.q('app/preferences')
  check(not prefs.get('autorun_enabled') and not prefs.get('autorun_on_torrent_added_enabled') and not prefs.get('scan_dirs') and not prefs.get('download_torrent_using_url'),'QBIT_AUTOMATION_ENABLED')
  check(all(x.get('progress')==1 and not re.search('checking|moving|allocating|downloading|metaDL',x.get('state',''),re.I) for x in torrent_info(t)),'QBIT_ACTIVE_DOWNLOAD_OR_MOVE')
 def producers(self):
  t=self.t;known=set(t.c['containers'].values())|set(t.c['other_producers']);logical=[t.pc['downloadsHostRoot'],*t.pc['mediaRoots'],*[s['hostRoot'] for s in t.pc['stores']]]
  native=[str(Path(n)/l[len('/mnt/user/'):]) for n in t.c['native_roots'] for l in logical]
  ids=t.docker('ps','-q').decode().split()
  for i in ids:
   d=t.inspect(i)
   if d['Name'].lstrip('/') in known:continue
   for m in d['Mounts']:
    if m.get('RW') and (not str(m.get('Source','')).rstrip('/') or any(inside(m['Source'],p) or inside(p,m['Source']) for p in logical+native)):raise Block('OTHER_WRITER:'+d['Name'])
  # Explicit launchers in root cron could defeat Docker restart-policy fencing.
  cron=t.command(['crontab','-l']).decode()
  check(not any(n in cron for n in known),'CRON_PRODUCER_LAUNCHER')
  # User-script scheduler launches are not silently assumed to be absent.
  for base in ['/etc/cron.d','/etc/cron.hourly','/etc/cron.daily']:
   for p in Path(base).glob('*'):
    if p.is_file() and 'pim-cleaner' not in p.name:
     text=p.read_text(errors='replace')
     check(not any(n in text for n in known),'SCHEDULED_PRODUCER:'+str(p))
 def enter(self):
  t=self.t;t.deadline=time.monotonic()+t.c['maintenance_timeout'];self.producers()
  if self.path.exists():
   self.record=read(self.path);check(self.record['version']==VERSION,'MAINTENANCE_VERSION')
  else:
   check(all(t.running(n) for n in t.c['containers'].values()),'CORE_SERVICE_NOT_RUNNING')
   names={**t.c['containers'],**{n:n for n in t.c['other_producers']}};self.record={'version':VERSION,'phase':'enter','services':{n:{'running':t.running(n),'restart':t.inspect(n)['HostConfig']['RestartPolicy']} for n in names.values()},'autostart':Path(t.c['autostart_file']).read_text(),'gate':(t.home/'ENABLED-V34').exists()};self.save()
  # Persist autostart state before modifying its on-disk list (Docker image).
  ap=Path(t.c['autostart_file']);original=self.record['autostart']
  filtered=''.join(line for line in original.splitlines(True) if not line.split() or line.split()[0] not in self.record['services'])
  check(ap.read_text() in (original,filtered),'AUTOSTART_DRIFT')
  text_atomic(ap,filtered)
  # Persist recovery intent before gate/restart-policy changes.
  for n in self.record['services']:
   if n!=t.c['containers']['pim']:t.docker('update','--restart=no',n)
  gate=t.home/'ENABLED-V34';saved=t.home/'ENABLED-V34.cleaner-v2'
  if gate.exists():check(not saved.exists(),'GATE_BACKUP_EXISTS');os.rename(gate,saved)
  name=t.c['containers']['pim']
  if t.running(name):
   # Signal only main.js, not Docker init's process group / transaction child.
   rows=t.docker('top',name,'-eo','pid,args').decode().splitlines()[1:];matches=[r.split()[0] for r in rows if len(r.split())==3 and Path(r.split()[1]).name=='node' and r.split()[2]=='/engine/worker/main.js']
   check(len(matches)==1,'PIM_MAIN_PID_AMBIGUOUS');os.kill(int(matches[0]),signal.SIGTERM);wait_stopped(t,name)
  self.lock=open(t.c['lock_path'],'a')
  until=time.monotonic()+min(30,t.c['maintenance_timeout'])
  while True:
   try:fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB);break
   except BlockingIOError:
    check(time.monotonic()<until,'PIM_LOCK_NOT_RELEASED');time.sleep(.2)
  transaction_check(t)
  for name in [t.c['containers'][role] for role in ['cross_seed','radarr','sonarr']]+t.c['other_producers']:
   if t.running(name):t.docker('kill','--signal=TERM',name);wait_stopped(t,name)
  self.producers();transaction_check(t)
  if not t.running(t.qname):t.docker('start',t.qname)
  self.fence();self.record['phase']='exclusive';self.save();return self
 def stop_qbit(self):
  t=self.t
  if t.running(t.qname):t.docker('kill','--signal=TERM',t.qname);wait_stopped(t,t.qname)
  self.record['phase']='filesystem';self.save()
 def restore(self):
  t=self.t;t.deadline=None
  # Called only after journals are terminal. Never restart producers over uncertainty.
  if self.lock:self.lock.close();self.lock=None
  if not self.record:return
  original=self.record['autostart']
  filtered=''.join(line for line in original.splitlines(True) if not line.split() or line.split()[0] not in self.record['services'])
  check(Path(t.c['autostart_file']).read_text() in (original,filtered),'AUTOSTART_DRIFT_DURING_RESTORE')
  if self.record['services'][t.qname]['running'] and not t.running(t.qname):t.docker('start',t.qname)
  if t.running(t.qname):
   for binary in ['iptables','ip6tables']:
    rule=['INPUT','!','-i','lo','-p','tcp','--dport',str(t.c['qbit_port']),'-m','comment','--comment','cleaner-v2','-j','REJECT']
    try:t.docker('exec',t.qname,binary,'-C',*rule)
    except Block:continue
    t.docker('exec',t.qname,binary,'-D',*rule)
  for n in [t.c['containers'][role] for role in ['radarr','sonarr','cross_seed']]+t.c['other_producers']:
   if self.record['services'][n]['running'] and not t.running(n):t.docker('start',n)
  t.health()
  saved=t.home/'ENABLED-V34.cleaner-v2'
  if self.record['gate'] and saved.exists():os.rename(saved,t.home/'ENABLED-V34')
  for n,prior in self.record['services'].items():
   if n==t.c['containers']['pim']:continue
   policy=prior['restart']['Name'];maximum=prior['restart'].get('MaximumRetryCount',0)
   t.docker('update','--restart='+policy+(':'+str(maximum) if policy=='on-failure' and maximum else ''),n)
  pim=t.c['containers']['pim']
  if self.record['services'][pim]['running'] and not t.running(pim):
   # The validated existing launcher recreates the --rm worker, including its lock.
   subprocess.Popen(['bash','/boot/config/pim-v33/pim-watcher-startup.sh'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
   until=time.monotonic()+60
   while True:
    try:
     if t.running(pim):break
    except Block:pass
    check(time.monotonic()<until,'PIM_RESTART_FAILED');time.sleep(.5)
  for n,prior in self.record['services'].items():
   if prior['running']:check(t.running(n),'SERVICE_RESTART_FAILED:'+n)
  text_atomic(t.c['autostart_file'],self.record['autostart'])
  self.record['phase']='restored';self.save();self.path.unlink()

def unlink_safe(entry,expected,missing_allowed=False):
 p=Path(entry);parent=p.parent
 # Walk every parent with nofollow, not just the immediate parent.
 fd=os.open('/',os.O_RDONLY|os.O_DIRECTORY)
 try:
  for part in parent.parts[1:]:
   new=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd);os.close(fd);fd=new
  # The directory descriptor anchors the lookup. A writer can still swap the
  # final name between this stat and unlink without exclusive access.
  try:s=os.stat(p.name,dir_fd=fd,follow_symlinks=False)
  except FileNotFoundError:
   check(missing_allowed,'UNEXPECTED_MISSING_FILE');os.fsync(fd);return False
  check([s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns]==expected,'UNLINK_IDENTITY_CHANGED')
  check(stat.S_ISREG(s.st_mode) or stat.S_ISLNK(s.st_mode),'UNLINK_TYPE')
  os.unlink(p.name,dir_fd=fd);os.fsync(fd);return True
 finally:os.close(fd)

def media_proof(group):
 for n in group['nodes']:
  if n['proof']=='current':
   check(n['media'],'MEDIA_PROOF_EMPTY')
   for m in n['media']:check(sig(m['native'])==n['signature'],'MEDIA_CHANGED')

def remaining_references(t,j):
 keys={n['key'] for g in j['groups'] for n in g['nodes']}
 maps=t.maps(t.qname)
 for torrent in t.torrents():
  for f in torrent['files']:
   name=f['name'];check(not name.startswith('/') and '..' not in Path(name).parts,'REFERENCE_PATH')
   p=t.resolve(t.translate(str(Path(torrent['save_path'])/name),maps),maps)
   st=os.stat(p);check(str(st.st_dev)+':'+str(st.st_ino) not in keys,'NEW_TORRENT_REFERENCE')

def api_stage(t,j,jp,revalidate=None):
 check(not j.get('unlink_intent') and not j['unlinked'],'FILESYSTEM_PROGRESS_IN_API_STAGE')
 if revalidate:revalidate(j)
 preflight_guards(j)
 for g in j['groups']:
  for h in g['hashes']:
   if h in j['removed']:continue
   present=any(x['hash']==h for x in torrent_info(t))
   if j.get('delete_intent')==h:
    check(not present,'DELETE_OUTCOME_REQUIRES_REVIEW');j['removed'].append(h);j['delete_intent']=None;durable(jp,j);continue
   check(not j.get('delete_intent'),'UNRESOLVED_DELETE_INTENT')
   check(present,'TORRENT_DISAPPEARED_WITHOUT_INTENT')
   export=t.q('torrents/export?hash='+h,binary=True);check(export.startswith(b'd') and len(export)>20,'TORRENT_EXPORT')
   ep=Path(jp).parent/(h+'.torrent')
   with open(ep,'wb') as f:os.chmod(ep,0o600);f.write(export);f.flush();os.fsync(f.fileno())
   current=next((x for x in torrent_info(t) if x['hash']==h),None)
   check(current is not None,'TORRENT_DISAPPEARED_WITHOUT_INTENT')
   j.setdefault('original_states',{}).setdefault(h,current.get('state'));durable(jp,j)
   t.mutation('torrents/stop',h);media_proof(g)
   if revalidate:
    revalidate(j);preflight_guards({'id':j['id'],'groups':[g]})
   j['delete_intent']=h;durable(jp,j);t.mutation('torrents/delete',h)
   j['removed'].append(h);j['delete_intent']=None;durable(jp,j)
 check(not j.get('delete_intent'),'UNRESOLVED_DELETE_INTENT')
 check(not set(j['removed']) & {x['hash'] for x in torrent_info(t)},'REMOVED_TORRENT_RETURNED')
 j['phase']='torrents_removed';durable(jp,j)

def unlink_entries(node):
 return [(x['path'],x['signature']) for x in node['links']]+[(a['path'],a['signature']) for a in node['aliases'] if a['role']!='media']

def filesystem_stage(t,j,jp,revalidate=None,external_exclusion=True,finalize=True):
 # Host Cleaner fences known writers. V2 revalidates without controlling external writers.
 check(not j.get('delete_intent'),'UNRESOLVED_DELETE_INTENT')
 if j.get('unlink_intent'):
  first=next((path for g in j['groups'] for n in g['nodes'] for path,_ in unlink_entries(n) if path not in j['unlinked']),None)
  check(j['unlink_intent']==first,'UNRESOLVED_UNLINK_INTENT')
 if external_exclusion:
  check(not any(t.running(n) for n in [t.c['containers'][role] for role in ['qbit','pim','radarr','sonarr','cross_seed']]+t.c['other_producers']),'PRODUCER_RUNNING')
 preflight_guards(j)
 for g in j['groups']:
  media_proof(g)
  for n in g['nodes']:
   issues=pin_guard_issues(n,g.get('hashes',[]))
   check(not issues,issues[0] if issues else 'PIN_GUARD_INVALID')
   roots=t.download_roots() if hasattr(t,'download_roots') else [str(Path(base)/t.pc['downloadsHostRoot'][len('/mnt/user/'):]) for base in t.c['native_roots']]
   check(all(not x.get('chained') and x.get('cleanup_proven') and x.get('owners') and set(x['owners']).issubset(g['hashes']) and any(inside(x['path'],r) for r in roots) for x in n['links']),'SYMLINK_NOT_PROVEN_CLEANABLE')
   for path,expected in unlink_entries(n):
    if path in j['unlinked']:continue
    media_proof(g)
    if revalidate:revalidate(j)
    missing=j.get('unlink_intent')==path
    # Validate remaining hardlink count before each unlink, including retained media aliases.
    if os.path.lexists(path) and not os.path.islink(path):
     survivors=[a for a in n['aliases'] if a['path'] not in j['unlinked']]
     check(os.stat(path).st_nlink==len(survivors),'HARDLINK_COUNT_CHANGED')
    j['unlink_intent']=path;durable(jp,j)
    unlink_safe(path,expected,missing_allowed=missing)
    j['unlinked'].append(path);j['unlink_intent']=None;durable(jp,j)
   for guard in n['guards']:
    if revalidate:revalidate(j)
    retire_guard(guard['path'],guard['hash'],j['id'])
  media_proof(g)
 check(not j.get('unlink_intent'),'UNRESOLVED_UNLINK_INTENT')
 if finalize:j['phase']='done';durable(jp,j)

def eligible_groups(groups,c):
 # null selects every independently eligible group; numeric caps remain opt-in.
 return [g for g in groups if not g['reasons']][:c['max_groups_per_run']]

def stale_candidates(t,s):
 # Only a ready Radarr guard whose former pin is absent, and a replacement
 # with an independently verified current guard, can be retired.
 errors=[e for e in s['errors'] if e.get('reason')=='GUARD_UNRESOLVED' and e.get('scope')=='proven_missing_terminal']
 if not errors:return []
 maps=t.maps(t.qname)
 active={v['hash'] for v in s['torrents']}
 used=set()
 for torrent in s['torrents']:
  for f in torrent['files']:
   name=f['name'];check(not name.startswith('/') and '..' not in Path(name).parts,'TORRENT_FILE_PATH')
   p=t.translate(str(Path(torrent['save_path'])/name),maps)
   if inside(p,'/mnt/user'):
    for root in t.c['native_roots']:used.add(str(Path(root)/p[len('/mnt/user/'):]))
   else:used.add(p)
 verified=set()
 for node in s['nodes'].values():
  if node['proof']!='current':continue
  for gr in node['guards']:
   g=gr['data']
   if g.get('app')!='radarr' or g.get('status')!='ready':continue
   if not any(inside(g.get('pin',''),store['root']) for store in t.pc['stores']):continue
   if any(m.get('app')=='radarr' and m.get('entity')==g.get('entityId') and m.get('file')==g.get('fileId') for m in node['media']):
    verified.add((g['entityId'],g['fileId']))
 output=[]
 for error in errors:
  target=error['target'];gp=Path(error['path'])
  if gp.parent not in [Path(root) for root in t.pc['guardRoots']]:continue
  if not any(inside(target,root) for root in t.pc['mediaRoots']):continue
  if not re.fullmatch(r'[a-f0-9]{24}\.json',gp.name):continue
  g=read(gp)
  if g.get('app')!='radarr' or g.get('status')!='ready' or g.get('pin')!=target:continue
  if gp.stem!=g.get('id') or Path(target).name!='.pim-seed-'+gp.stem+'.keep':continue
  if not isinstance(g.get('hashes'),list) or not g['hashes'] or set(g['hashes']) & active:continue
  if set(error.get('hashes',[]))!=set(g['hashes']):continue
  rows=[r for r in s['db']['radarr'] if r['entity']==g.get('entityId')]
  if len(rows)!=1 or rows[0]['file']==g.get('fileId'):continue
  if (g['entityId'],rows[0]['file']) not in verified:continue
  if os.path.lexists(target):continue
  # The full native absence has already been checked and scoped by scan().
  matches=[e for e in s['errors'] if e.get('target')==target]
  links=[e for e in matches if e['reason']=='UNRESOLVED_LINK' and e.get('scope')=='proven_missing_terminal']
  if len(matches)!=len(links)+1:continue
  physical=[str(Path(n)/t.pc['downloadsHostRoot'][len('/mnt/user/'):]) for n in t.c['native_roots']]
  observed=[]
  for e in links:
   p=e['path']
   if not any(inside(p,r) for r in physical) or p in used or not os.path.islink(p) or os.readlink(p)!=target:
    observed=[];break
   observed.append({'path':p,'target':target,'signature':sig(p)})
  if len(observed)!=len(links):continue
  output.append({'guard':str(gp),'sha256':hashlib.sha256(gp.read_bytes()).hexdigest(),
                 'target':target,'entity':g['entityId'],'old_file':g['fileId'],
                 'new_file':rows[0]['file'],'links':sorted(observed,key=lambda x:x['path'])})
 return output[:20]

def archive_stale(t,candidates):
 # Caller holds Cleaner maintenance exclusivity. Archive immutable guards;
 # the only unlinks allowed are verified broken symlinks under Downloads.
 archived=removed=0
 for c in candidates:
  gp=Path(c['guard']);home=t.state/'stale-references'/gp.stem
  check(not os.path.lexists(home),'STALE_ARCHIVE_ALREADY_EXISTS')
  check(hashlib.sha256(gp.read_bytes()).hexdigest()==c['sha256'],'STALE_GUARD_CHANGED')
  check(not os.path.lexists(c['target']),'STALE_PIN_REAPPEARED')
  home.parent.mkdir(parents=True,exist_ok=True)
  sync_dir(home.parent.parent)
  check(os.stat(gp.parent).st_dev==os.stat(home.parent).st_dev,'STALE_ARCHIVE_CROSS_DEVICE')
  record={'version':1,'original_guard':str(gp),'sha256':c['sha256'],'old_file':c['old_file'],
          'new_file':c['new_file'],'broken_symlinks':c['links'],'created_at':time.time()}
  # Publish the archive directory only once it contains its durable manifest.
  with tempfile.TemporaryDirectory(prefix='.pending-',dir=home.parent) as stage:
   durable(Path(stage)/'manifest.json',record)
   check(not os.path.lexists(home),'STALE_ARCHIVE_ALREADY_EXISTS')
   os.rename(stage,home);sync_dir(home.parent)
  for item in c['links']:
   p=item['path']
   check(os.path.islink(p) and os.readlink(p)==item['target'],'STALE_LINK_CHANGED')
   unlink_safe(p,item['signature']);removed+=1
  check(hashlib.sha256(gp.read_bytes()).hexdigest()==c['sha256'],'STALE_GUARD_CHANGED')
  os.replace(gp,home/'guard.json');sync_dir(home);sync_dir(gp.parent);archived+=1
  record['completed_at']=time.time();durable(home/'manifest.json',record)
 return archived,removed

def mutation_pending(j):
 return j and j.get('phase')!='done' and any(j.get(k) for k in ('removed','delete_intent','unlinked','unlink_intent'))

def check_candidates(groups,snap,c):
 fresh={g['id']:g for g in plans(snap,c)}
 for g in groups:
  check(g['id'] in fresh and not fresh[g['id']]['reasons'] and fresh[g['id']]['nodes']==g['nodes'],'CANDIDATE_CHANGED')

def check_recovery(t,j,c):
 if j['phase']=='prepared' and not mutation_pending(j):
  snap=t.scan()
  check(snap['db']==j['db'],'ARR_DATABASE_CHANGED_DURING_RECOVERY')
  check_candidates(j['groups'],snap,c)
  return
 db,_=t.databases();check(db==j['db'],'ARR_DATABASE_CHANGED_DURING_RECOVERY')
 for g in j['groups']:
  check(not set(g['hashes']) & set(c['keep_hashes']),'RECOVERY_TORRENT_PROTECTED')
  check(g['hashes'] or c['orphans'],'RECOVERY_ORPHANS_DISABLED')
 if j['phase']=='prepared':
  # A partially deleted group can split. Validate its remaining components
  # against the fresh graph while retaining the original group policy.
  gone=set(j['removed'])|{j.get('delete_intent')}
  remaining={h for g in j['groups'] for h in g['hashes']} - gone
  if not remaining:return
  snap=t.scan()
  check(snap['db']==j['db'],'ARR_DATABASE_CHANGED_DURING_RECOVERY')
  live={x['hash']:x for x in snap['torrents']}
  fresh={h:g for g in plans(snap,c) for h in g['hashes']}
  for g in j['groups']:
   remaining_group=set(g['hashes'])-gone
   nodes={n['key']:n for n in g['nodes']}
   for h in remaining_group:
    check(h in fresh,'TORRENT_DISAPPEARED_WITHOUT_INTENT')
    current=fresh[h]
    check(not current['reasons'] and set(current['hashes'])<=remaining_group,'RECOVERY_TORRENT_PROTECTED')
    for n in current['nodes']:
     old=nodes.get(n['key'])
     check(old and all(n[k]==old[k] for k in ('signature','aliases','guards','media','proof')),'CANDIDATE_CHANGED')
    check(all(not torrent_reasons(live[h],c,n['proof']) for n in nodes.values()),'RECOVERY_TORRENT_PROTECTED')
    expected={n['key'] for n in nodes.values() if h in n['hashes']}
    check(set(snap['owners'][h])==expected,'CANDIDATE_CHANGED')

def run(c,t,apply=False):
 # Recovery is consulted BEFORE planning. A disappeared torrent cannot hide intent.
 jp=t.state/'transaction.json';pending=read(jp) if jp.exists() else None
 if (t.state/'maintenance.json').exists() and (pending is None or pending['phase']=='done'):
  check(apply and c['enabled'] and not c['dry_run'],'SERVICE_RECOVERY_REQUIRES_APPLY')
  recovery=Window(t);recovery.record=read(recovery.path);recovery.restore()
 if pending and pending['phase']=='done':pending=None
 if not pending:
  snap=t.scan();groups=plans(snap,c);eligible=eligible_groups(groups,c)
  stale=stale_candidates(t,snap)
  report={'version':VERSION,'mode':'dry-run','groups':groups,'errors':snap['errors'],'entries':snap['entries'],'selected':len(eligible),'stale_candidates':len(stale)}
  if not apply or not c['enabled'] or c['dry_run'] or (not eligible and not stale):return report
 else:
  check(apply and c['enabled'] and not c['dry_run'],'RECOVERY_REQUIRES_APPLY');eligible=pending['groups'];report={'version':VERSION,'mode':'recovery'}
 w=Window(t);archived=removed_links=0
 try:
  w.enter()
  if pending is None:
   fresh=t.scan();check_candidates(eligible,fresh,c)
   preflight_guards({'id':'preflight-'+str(time.time_ns()),'groups':eligible})
   if stale:
    check(stale==stale_candidates(t,fresh),'STALE_CANDIDATE_CHANGED')
    archived,removed_links=archive_stale(t,stale)
   if not eligible:
    report.update(mode='completed',removed_torrents=0,removed_entries=0,archived_stale_guards=archived,removed_stale_links=removed_links)
    w.restore();return report
   pending={'id':'cleaner-v2-'+str(time.time_ns()),'phase':'prepared','groups':eligible,'removed':[],'unlinked':[],'delete_intent':None,'unlink_intent':None,'db':fresh['db']}
   durable(jp,pending)
  else:
   check_recovery(t,pending,c)
  if pending['phase']=='prepared':api_stage(t,pending,jp)
  remaining_references(t,pending);w.stop_qbit();filesystem_stage(t,pending,jp)
  report.update(mode='completed',removed_torrents=len(pending['removed']),removed_entries=len(pending['unlinked']),archived_stale_guards=archived,removed_stale_links=removed_links)
  w.restore();return report
 except BaseException:
  tx=read(jp) if jp.exists() else None
  if not mutation_pending(tx):
   if tx and tx.get('phase')!='done':
    for h,state in tx.get('original_states',{}).items():
     if state not in ('stoppedUP','pausedUP'):t.mutation('torrents/start',h)
   if w.record:w.restore()
  # Otherwise keep writers stopped and retain maintenance ledger for recovery.
  raise
 finally:
  if w.lock:w.lock.close()

def pool_usage(c):
 out={}
 for root in c['native_roots']:
  if os.path.isdir(root):
   v=os.statvfs(root);out[root]={'free':v.f_bfree*v.f_frsize,'total':v.f_blocks*v.f_frsize}
 return out

def install(dest,persist=False):
 import shutil,shlex
 dest=Path(dest).resolve();check(str(dest).startswith('/mnt/') or not persist,'INSTALL_DESTINATION')
 source=Path(__file__).resolve();release=dest/'releases'/VERSION
 check(not release.exists(),'RELEASE_ALREADY_INSTALLED')
 check((source.parent/'manifest.json').is_file(),'MANIFEST_MISSING')
 manifest=read(source.parent/'manifest.json')
 for name,h in manifest['sha256'].items():check(hashlib.sha256((source.parent/name).read_bytes()).hexdigest()==h,'RELEASE_CHECKSUM')
 release.mkdir(parents=True)
 for name in ['cleaner.py','config.json','manifest.json']:shutil.copy2(source.parent/name,release/name)
 config_path=dest/'config.json'
 if not config_path.exists():shutil.copy2(source.parent/'config.json',config_path)
 validate(read(config_path));os.chmod(config_path,0o600)
 old=dest/'current'
 if old.is_symlink():text_atomic(dest/'previous-release.txt',os.readlink(old))
 elif old.exists():raise Block('CURRENT_NOT_SYMLINK')
 tmp=dest/'current.new';tmp.symlink_to(release);os.replace(tmp,old)
 if persist:
  go=Path('/boot/config/go');check(go.is_file(),'UNRAID_GO_MISSING')
  backup=dest/'go.before-cleaner-v2'
  if not backup.exists():shutil.copy2(go,backup)
  line='python3 '+shlex.quote(str(dest/'current/cleaner.py'))+' --config '+shlex.quote(str(config_path))+' --sync-cron # CLEANER_V2_BOOT'
  text=go.read_text();check('CLEANER_V2_BOOT' not in text,'BOOT_ENTRY_EXISTS')
  text_atomic(go,text.rstrip()+'\n'+line+'\n');sync_cron(config_path,dest/'current/cleaner.py')
 return {'installed':str(release),'config':str(config_path),'persistent':persist,'default':'dry-run'}

def sync_cron(config_path,program):
 import shlex
 c=validate(read(config_path));hour,minute=map(int,c['schedule'].split(':'))
 current=cmd(['crontab','-l']).decode();lines=[l for l in current.splitlines() if '# CLEANER_V2_CRON' not in l]
 invocation='python3 '+shlex.quote(str(program))+' --config '+shlex.quote(str(config_path))+' --apply'
 lines.append(f'{minute} {hour} * * * '+invocation+' # CLEANER_V2_CRON')
 cmd(['crontab','-'],input=('\n'.join(lines)+'\n').encode())

def automatic_run(c,t,config_path):
 try:
  before=pool_usage(c);result=run(c,t,True);after=pool_usage(c)
  result['pool_free_delta_observed']={r:after[r]['free']-v['free'] for r,v in before.items() if r in after}
  result['allocation_note']='Observed pool delta includes concurrent unrelated writes and snapshots; not guaranteed attributable savings.'
  durable(t.state/'last-report.json',result);return result
 except BaseException as e:
  # Never restore stale queues/media. The transaction/maintenance ledgers remain.
  disabled={**c,'enabled':False,'dry_run':True}
  durable(config_path,disabled)
  durable(t.state/'critical-error.json',{'version':VERSION,'at':time.time(),'reason':type(e).__name__+':'+str(e),'automatic_disabled':True})
  raise

def notify_cleaner(result=None,error=None,state=None,test=False):
 # Use Unraid's existing Telegram notification agent, not a second bot.
 # The normal Unraid settings route to browser only, so request agent bit 4.
 failed=error is not None
 problems=(result or {}).get('errors') or []
 removed=(result or {}).get('removed_torrents',0)
 archived=(result or {}).get('archived_stale_guards',0)
 links=(result or {}).get('removed_stale_links',0)
 entries=(result or {}).get('removed_entries',0)
 severity='alert' if failed else ('warning' if problems else 'normal')
 moment=time.strftime('%d/%m/%Y %H:%M',time.localtime())
 subject=('ECHEC Cleaner' if failed else 'Bilan nocturne Cleaner')+' - Tower'
 if test:subject='TEST - '+subject
 lines=['Cleaner Unraid | '+moment]
 if test:lines+=['TEST avec rapport historique : aucune suppression déclenchée par ce message.']
 if failed:
  lines+=['ECHEC du passage : '+(type(error).__name__+': '+str(error)).replace('\\n',' ')[:250],
          'Verifier Cleaner, la queue PIM et le journal de maintenance.',
          'Cleaner peut avoir ete automatiquement desactive par securite.']
 else:
  lines+=['Statut : '+('terminé' if (result or {}).get('mode')=='completed' else 'aucun nettoyage nécessaire'),
          'Torrents supprimés : '+str(removed),
          'Entrées nettoyées : '+str(entries),
          'Guards obsolètes archivés : '+str(archived),
          'Liens obsolètes supprimés : '+str(links),
          'Groupes analysés : '+str(len(result.get('groups',[]))),
          'Anomalies : '+str(len(problems))]
  groups=[g for g in result.get('groups',[]) if not g.get('reasons')]
  names=[t.get('name','sans nom') for g in groups[:result.get('selected',0)] for t in g.get('torrents',[])]
  if removed and names:
   lines+=['Torrents :']
   lines+=['- '+str(n).replace('\\n',' ').replace('\\r',' ')[:105] for n in names[:6]]
   if len(names)>6:lines+=['... et '+str(len(names)-6)+' autres']
  if problems:
   counts={}
   for item in problems:
    key=str(item.get('reason','UNKNOWN'))[:65]
    counts[key]=counts.get(key,0)+1
   lines+=['Anomalies : '+', '.join(k+' x'+str(v) for k,v in sorted(counts.items()))[:400]]
  deltas=result.get('pool_free_delta_observed') or {}
  noteworthy=[(p,v) for p,v in deltas.items() if isinstance(v,(float,int)) and abs(v)>=1048576]
  if noteworthy:
   lines+=['Espace libre observé : '+', '.join(Path(p).name+' '+('+' if v>=0 else '')+format(v/1024**3,'.2f')+' Gio' for p,v in noteworthy[:5])]
   lines+=['Variation du pool, pouvant inclure d autres écritures.']
 if failed:description='Echec du Cleaner : vérification nécessaire'
 elif problems:description=str(len(problems))+' anomalie(s) détectée(s)'
 else:description=str(removed)+' torrent(s) supprimé(s), '+str(archived)+' guard(s) archivé(s)'
 args=['/usr/local/emhttp/webGui/scripts/notify','-e','Cleaner Tower',
       '-s',subject,'-d',description,'-i',severity+' 4',
       '-m','\\n'.join(lines)[:3200],'-b','add']
 status={'at':time.time(),'severity':severity,'result':'submission_failed','detail':'not run'}
 try:
  proc=subprocess.run(args,capture_output=True,timeout=30,check=False)
  status['exit_code']=proc.returncode
  status['result']='submitted_to_unraid' if proc.returncode==0 else 'submission_failed'
  status['detail']='Unraid accepted command (Telegram receipt is not confirmed)' if proc.returncode==0 else 'Unraid notification command failed'
 except (OSError,subprocess.SubprocessError) as exc:
  status['detail']=type(exc).__name__
 if state is not None:
  try:durable(Path(state)/'last-telegram.json',status)
  except OSError:pass
 if status['result']!='submitted_to_unraid':
  print('Cleaner Telegram notification submission failed: '+status['detail'],file=sys.stderr)
 return status

def main():
 p=argparse.ArgumentParser();p.add_argument('--config');p.add_argument('--apply',action='store_true');p.add_argument('--install');p.add_argument('--persist',action='store_true');p.add_argument('--sync-cron',action='store_true');args=p.parse_args()
 if args.install:print(json.dumps(install(args.install,args.persist)));return
 check(args.config,'CONFIG_REQUIRED')
 if args.sync_cron:sync_cron(Path(args.config).resolve(),Path(__file__).resolve());return
 c=validate(read(args.config));t=Tower(c)
 if args.apply:
  t.state.mkdir(parents=True,exist_ok=True)
  with open(t.state/'run.lock','a') as f:
   fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB);result=automatic_run(c,t,args.config)
  try:notify_cleaner(result=result,state=t.state)
  except Exception as e:print('TELEGRAM_REPORT_ERROR: '+type(e).__name__,file=sys.stderr)
 else:result=run(c,t)
 print(json.dumps(result,indent=2))
if __name__=='__main__':
 try:main()
 except Exception as e:
  if '--apply' in sys.argv:
   try:notify_cleaner(error=e)
   except Exception:print('TELEGRAM_FAILURE_ALERT_ERROR',file=sys.stderr)
  print(json.dumps({'status':'BLOCK','reason':str(e)}),file=sys.stderr);sys.exit(2)
