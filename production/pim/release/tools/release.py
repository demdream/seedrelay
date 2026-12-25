"""Versioned code install and safety gate. Never enables a service or edits Docker."""
import argparse,hashlib,json,os,shutil
from pathlib import Path

def verify(package):
 p=Path(package);m=json.loads((p/'manifest.json').read_text())
 for rel,digest in m['files'].items():
  f=p/rel
  if Path(rel).is_absolute() or '..' in Path(rel).parts or f.is_symlink() or hashlib.sha256(f.read_bytes()).hexdigest()!=digest:raise ValueError('integrity: '+rel)
 return m

def gate(home,queue):
 home=Path(home);queue=Path(queue);running={}
 for p in (queue/'jobs').glob('*.json'):
  j=json.loads(p.read_text())
  if j['state']=='RUNNING':running['v34-'+j['txId']+'.json']=j
 if len(running)>1:raise ValueError('multiple running jobs')
 for app in ['radarr','sonarr']:
  for folder in ['transactions','transactions-v2','batches','pin-migrations']:
   for p in (home/'runtime'/app/'state'/folder).glob('*.json'):
    t=json.loads(p.read_text())
    if t.get('phase') not in ['done','rolled-back','committed'] and p.name not in running:raise ValueError('unowned unfinished transaction: '+str(p))
 if (home/'cleaner/AUTO_ENABLED').exists():raise ValueError('Cleaner must remain disabled')

def install(package,home,apply=False):
 package=Path(package).resolve();home=Path(home);m=verify(package)
 if home.is_symlink() or home.resolve()!=home:raise ValueError('physical PIM_HOME required')
 dest=home/'releases'/m['version']
 if dest.exists():raise ValueError('version already exists')
 if not apply:return {'destination':str(dest),'mutations':0}
 stage=dest.with_name(dest.name+'.installing');stage.parent.mkdir(parents=True,exist_ok=True)
 if stage.exists():raise ValueError('unfinished installation')
 shutil.copytree(package,stage);verify(stage)
 for p in stage.rglob('*'):
  if p.is_file():
   with p.open('rb') as f:os.fsync(f.fileno())
 os.rename(stage,dest);fd=os.open(dest.parent,os.O_RDONLY);os.fsync(fd);os.close(fd)
 for name in ['events','jobs','logs']:
  d=home/'queue-v34'/name;d.mkdir(parents=True,exist_ok=True)
  if os.geteuid()==0:os.chown(d,99,100)
  os.chmod(d,0o2770)
 return {'installed':str(dest),'activated':False}

if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('command',choices=['verify','gate','install']);p.add_argument('first');p.add_argument('second',nargs='?');p.add_argument('--apply',action='store_true');a=p.parse_args()
 if a.command=='verify':print(json.dumps({'version':verify(a.first)['version'],'integrity':'OK'}))
 elif a.command=='gate':gate(a.first,a.second)
 else:print(json.dumps(install(a.first,a.second,a.apply)))
