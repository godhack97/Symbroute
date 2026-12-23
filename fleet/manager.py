"""Central root-operated, serial source/index queue; registry and status stay private."""
import argparse,base64,datetime,fcntl,hashlib,json,os,re,shlex,shutil,signal,subprocess,sys,tarfile,tempfile,time
from pathlib import Path

HERE=Path(__file__).resolve().parent
BASE=Path(os.environ.get('SYMBROUTE_FLEET_HOME','/srv/symbroute/fleet'))
SSH=['ssh','-T','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=12','-o','ServerAliveInterval=20','-o','ServerAliveCountMax=2']

def database_sql(config,query):
    p=subprocess.run(['docker','exec','-i',config['index_db_container'],'psql','-X','-qAt','-v','ON_ERROR_STOP=1','-U',config['index_db_user'],'-d',config['index_db_name']],input=query,capture_output=True,text=True,timeout=30)
    if p.returncode:raise RuntimeError('registry_database_update_failed')

def json_sql(value):
    encoded=base64.b64encode(json.dumps(value).encode()).decode()
    return "convert_from(decode('"+encoded+"','base64'),'UTF8')::jsonb"

def save_state(config,slug,state):
    atomic_json(BASE/'status'/(slug+'.json'),state)
    database_sql(config,"UPDATE project_registry SET status="+json_sql(state)+",updated_at=clock_timestamp() WHERE project='"+slug+"';")

def enroll(registry):
    queries=[]
    for p in registry['projects']:
        slug=p['project']
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,119}',slug):raise ValueError('Invalid registry slug')
        f=BASE/'status'/(slug+'.json')
        state=json.loads(f.read_text()) if f.exists() else {'status':'pending' if p.get('enabled',True) else 'blocked','reason':p.get('blocked_reason')}
        settings={'domains':p.get('domains',[]),'source_kind':'curated-working-tree','external_sync':p.get('external_sync',False)}
        queries.append("INSERT INTO project_registry(project,settings,status) VALUES('"+slug+"',"+json_sql(settings)+","+json_sql(state)+") ON CONFLICT(project) DO UPDATE SET settings=excluded.settings,status=excluded.status,updated_at=clock_timestamp();")
    database_sql(registry['runtime'],'BEGIN;'+''.join(queries)+'COMMIT;')

def atomic_json(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(dir=path.parent,prefix='.state-')
    with os.fdopen(fd,'w') as stream:json.dump(value,stream,ensure_ascii=False,indent=2)
    os.replace(tmp,path)

def remote_cmd(project,command):
    if project['alias']=='local':return ['sh','-c',command]
    return SSH+[project['alias'],command]

def collect(project,work):
    cfg={k:project[k] for k in ('root','max_files','max_bytes','max_file_bytes') if k in project}
    arg=base64.b64encode(json.dumps(cfg).encode()).decode()
    command='p=$(command -v python3 || command -v python || true); test -n "$p" && "$p" - '+shlex.quote(arg)
    archive=work/'snapshot.tar.gz'
    with archive.open('wb') as out:
        result=subprocess.run(remote_cmd(project,command),input=HERE.joinpath('collect.py').read_bytes(),stdout=out,stderr=subprocess.PIPE,timeout=300)
    if result.returncode:
        for reason in ('no_selected_source_files','source_budget_exceeded','source_root_missing','source_file_unreadable'):
            if reason.encode() in result.stderr:raise RuntimeError(reason)
        raise RuntimeError('source_transfer_failed')
    if archive.stat().st_size>140*1024*1024:raise RuntimeError('archive_budget_exceeded')
    stage=work/'source';stage.mkdir();total=0;count=0;seen=set()
    with tarfile.open(archive,'r:gz') as tar:
        for member in tar:
            name=member.name;parts=Path(name).parts
            if not member.isfile() or Path(name).is_absolute() or '..' in parts or not parts or name in seen:raise RuntimeError('unsafe_archive_member')
            if member.size>int(project.get('max_file_bytes',1048576)) and name!='.symbroute-manifest.json':raise RuntimeError('source_file_budget_exceeded')
            total+=member.size;count+=1
            if total>int(project.get('max_bytes',100*1024*1024))+65536 or count>int(project.get('max_files',12000))+1:raise RuntimeError('source_budget_exceeded')
            target=stage/name;target.parent.mkdir(parents=True,exist_ok=True)
            with tar.extractfile(member) as src,target.open('wb') as dst:shutil.copyfileobj(src,dst)
            target.chmod(0o600);seen.add(name)
    manifest=json.loads(stage.joinpath('.symbroute-manifest.json').read_text())
    checksum=hashlib.sha256()
    for path in sorted(stage.rglob('*'),key=lambda p:str(p.relative_to(stage)).encode()):
        if path.is_file() and path.name!='.symbroute-manifest.json':checksum.update(str(path.relative_to(stage)).encode()+b'\0'+hashlib.sha256(path.read_bytes()).digest())
    if manifest.get('sha256')!=checksum.hexdigest() or manifest.get('files')!=count-1:raise RuntimeError('source_manifest_mismatch')
    manifest.update({'domains':project.get('domains',[]),'source_kind':'curated-working-tree','project':project['project'],'publication_status':project.get('publication_status','source-tree'), 'captured_at':datetime.datetime.now(datetime.timezone.utc).isoformat()})
    stage.joinpath('.symbroute-manifest.json').write_text(json.dumps(manifest))
    for path in stage.rglob('*'):os.chown(path,10001,10001)
    os.chown(stage,10001,10001)
    return stage,manifest

def run_import(project,home,kind,config):
    slug=project['project'];container='symbroute-fleet-'+hashlib.sha256(slug.encode()).hexdigest()[:12]+'-'+kind
    data=home/'data';data.mkdir(exist_ok=True);os.chown(data,10001,10001)
    cmd=['docker','run','--rm','--name',container,'--network',config.get('network','symbroute_private'),'--env-file',config['env_file'],'--cpus','1','--memory',config.get('import_memory','1024m'),'--cap-drop','ALL','--security-opt','no-new-privileges:true','-e','SYMBROUTE_PROJECT='+slug,'-e','SYMBROUTE_IMPORT_PAUSE_MS=50','-v',str(home/'source')+':/source:ro','-v',str(data)+':/data']
    if kind=='schema':cmd+=['-e','SYMBROUTE_DATABASE=main','-e','SYMBROUTE_SCHEMA_JSON=/metadata/catalog.json','-e','SYMBROUTE_SCHEMA_GRANULARITY=tables','-v',str(home/'catalog.json')+':/metadata/catalog.json:ro']
    cmd += [config['importer_image']]
    if kind=='schema':cmd+=['python','schema_index.py']
    try:
        p=subprocess.run(cmd,capture_output=True,text=True,timeout=2400)
        # Import logs can contain private paths: retain locally, not in public status.
        log=home/(kind+'-import.log');log.write_text(p.stdout+'\n'+p.stderr);log.chmod(0o600)
        if p.returncode:raise RuntimeError(kind+'_import_failed')
        rows=[]
        for line in p.stdout.splitlines():
            try:rows.append(json.loads(line))
            except ValueError:pass
        if not rows:raise RuntimeError(kind+'_import_missing_summary')
        return rows[-1]
    finally:subprocess.run(['docker','rm','-f',container],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)

def schema_capture(project,home):
    mode=project.get('schema_mode','none')
    if mode=='none':return None
    if mode=='php':
        env=base64.b64encode(json.dumps({'root':project['root']}).encode()).decode()
        # Decode the root argument without shell interpolation in PHP source.
        script=HERE.joinpath('mysql_catalog.php').read_text().replace('__CONFIG_B64__',env)
        if project.get('php'):
            command=shlex.quote(project['php'])+' -d display_errors=0 -d log_errors=0'
        else:
            check='exit(class_exists("PDO") && in_array("mysql",PDO::getAvailableDrivers()) ? 0 : 1);'
            command='for p in php /usr/bin/php[0-9].[0-9] /opt/php*/bin/php /opt/remi/php*/root/usr/bin/php /usr/local/bin/php; do if command -v "$p" >/dev/null 2>&1 && "$p" -r '+shlex.quote(check)+' >/dev/null 2>&1; then exec "$p" -d display_errors=0 -d log_errors=0; fi; done; exit 3'

    elif mode=='docker_postgres':
        catalog_file=HERE.parent/'importer/catalog.sql'
        if not catalog_file.exists():catalog_file=HERE.parent/'catalog.sql'
        script="BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;\nSET LOCAL statement_timeout='15s';\n"+catalog_file.read_text()+"\nCOMMIT;\n"
        inner='exec psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
        command='docker exec -i '+shlex.quote(project['schema_container'])+' sh -c '+shlex.quote(inner)
    elif mode=='node_mysql':
        script=HERE.joinpath('mysql_catalog.js').read_text();command='docker exec -i '+shlex.quote(project['schema_container'])+' node -'
    else:raise RuntimeError('unsupported_schema_mode')
    script=script.replace('__PACKAGE_JSON_B64__',base64.b64encode(project.get('schema_package','/app/package.json').encode()).decode())
    script=script.replace('__QUERIES_B64__',base64.b64encode(HERE.joinpath('mysql_queries.json').read_bytes()).decode())
    p=subprocess.run(remote_cmd(project,command),input=script,capture_output=True,text=True,timeout=90)
    if p.returncode:
        diagnostic=''
        for line in p.stderr.splitlines():
            if line.startswith('schema_error:'):
                try:
                    d=json.loads(line[len('schema_error:'):]);phase=d.get('phase','');code=str(d.get('code',''))
                    if re.fullmatch(r'[A-Za-z0-9_]{0,40}',phase) and re.fullmatch(r'[A-Za-z0-9_]{0,40}',code):diagnostic=':'+phase+':'+code
                except ValueError:pass
        raise RuntimeError('schema_catalog_export_failed'+diagnostic)
    try:catalog=json.loads(p.stdout)
    except ValueError:raise RuntimeError('invalid_catalog_snapshot')
    if catalog.get('format')!=1 or not catalog.get('tables'):raise RuntimeError('empty_catalog_snapshot')
    if len(p.stdout)>32*1024*1024:raise RuntimeError('catalog_budget_exceeded')
    payload=json.dumps(catalog,ensure_ascii=False,sort_keys=True,separators=(',',':'))
    tmp=home/'catalog.json.new';tmp.write_text(payload);tmp.chmod(0o600);os.chown(tmp,10001,10001);os.replace(tmp,home/'catalog.json')
    return hashlib.sha256(payload.encode()).hexdigest()

def config_hash(project):
    fields=('alias','root','schema_mode','schema_container','schema_package','php','domains','max_files','max_bytes','max_file_bytes','prepare_source')
    return hashlib.sha256(json.dumps({k:project.get(k) for k in fields},sort_keys=True).encode()).hexdigest()

def process(project,state,config):
    if shutil.disk_usage(BASE).free<int(config.get('min_free_bytes',8*1024**3)):raise RuntimeError('central_disk_budget_low')
    slug=project['project'];home=BASE/'projects'/slug;home.mkdir(parents=True,exist_ok=True)
    state.update({'status':'running','last_attempt':time.time()});save_state(config,slug,state)
    # Optional root-owned local adapter, never accepted through the search API.
    if project.get('prepare_source'):
        command=project['prepare_source']
        if project['alias']!='local' or not isinstance(command,list) or not command or not all(isinstance(s,str) for s in command) or not Path(command[0]).is_absolute():raise RuntimeError('invalid_prepare_source')
        result=subprocess.run(command,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=120)
        if result.returncode:raise RuntimeError('prepare_source_failed')
    with tempfile.TemporaryDirectory(dir=home,prefix='transfer-') as tmp:
        stage,manifest=collect(project,Path(tmp));changed=not (home/'source').is_dir() or state.get('code_sha256')!=manifest['sha256'] or state.get('domains')!=project.get('domains',[])
        if changed:
            current=home/'source';previous=home/'previous'
            if previous.exists():shutil.rmtree(previous)
            if current.exists():os.replace(current,previous)
            os.replace(stage,current)
            try:summary=run_import(project,home,'code',config)
            except BaseException:
                shutil.rmtree(current)
                if previous.exists():os.replace(previous,current)
                raise
            if previous.exists():shutil.rmtree(previous)
            state.update({'code_sha256':manifest['sha256'],'code_nodes':summary['nodes'],'code_edges':summary['edges'],'code_published_at':time.time()})
        state.update({'source_files':manifest['files'],'source_bytes':manifest['bytes'],'sensitive_files_skipped':manifest['sensitive_files_skipped'],'code_ready':True,'domains':project.get('domains',[])})
    try:
        fingerprint=schema_capture(project,home)
        if fingerprint is None:state['schema_status']='not_configured'
        else:
            if changed or state.get('schema_sha256')!=fingerprint:
                summary=run_import(project,home,'schema',config);state.update({'schema_sha256':fingerprint,'schema_nodes':summary['nodes'],'schema_relations':summary['relations'],'schema_published_at':time.time()})
            state['schema_status']='ready';state.pop('schema_error',None)
    except Exception as error:
        state.update({'schema_status':'failed','schema_error':str(error) if isinstance(error,RuntimeError) else type(error).__name__})
    state.update({'status':'ready' if state.get('schema_status')!='failed' else 'partial','last_success':time.time()});state.pop('error',None)
    return state

def main():
    def interrupted(*args):raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM,interrupted)
    signal.signal(signal.SIGINT,interrupted)
    parser=argparse.ArgumentParser();parser.add_argument('--max-projects',type=int,default=2);parser.add_argument('--project');parser.add_argument('--force',action='store_true');parser.add_argument('--status',action='store_true');parser.add_argument('--register',action='store_true');args=parser.parse_args()
    registry=json.loads(BASE.joinpath('projects.json').read_text());config=registry['runtime']
    BASE.joinpath('status').mkdir(parents=True,exist_ok=True)
    if args.register:
        enroll(registry);return
    if args.status:
        print(json.dumps({p.stem:json.loads(p.read_text()) for p in (BASE/'status').glob('*.json')},ensure_ascii=False));return
    with BASE.joinpath('.queue.lock').open('w') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return
        projects=[p for p in registry['projects'] if p.get('enabled',True) and not p.get('external_sync') and (not args.project or p['project']==args.project)]
        def state_for(p):
            file=BASE/'status'/(p['project']+'.json');return json.loads(file.read_text()) if file.exists() else {}
        projects.sort(key=lambda p:(state_for(p).get('code_ready',False),p.get('priority',100),state_for(p).get('last_attempt',0),p['project']))
        done=0
        for project in projects:
            slug=project['project']
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,119}',slug) or not re.fullmatch(r'[A-Za-z0-9._-]+',project['alias']):raise ValueError('Invalid registry slug or SSH alias')
            if not Path(project['root']).is_absolute() or project['root'] in ['/','/root','/home','/srv','/var/www']:raise ValueError('Use an explicit project source root')
            state=state_for(project);period=project.get('interval_hours',6)*3600
            if not args.force and not args.project and state.get('config_hash')==config_hash(project):
                last=state.get('last_success',0) if state.get('status') in ('ready','partial') else state.get('last_attempt',0)
                wait=period if state.get('status') in ('ready','partial') else 1800
                if last and time.time()-last<wait:continue
            print(json.dumps({'project':slug,'event':'start'}),flush=True)
            state['config_hash']=config_hash(project)
            if args.force:state.pop('code_sha256',None)
            try:state=process(project,state,config)
            except Exception as error:
                state.update({'status':'no_source_code' if str(error)=='no_selected_source_files' else 'failed','last_attempt':time.time(),'error':str(error) if isinstance(error,RuntimeError) else type(error).__name__})
            save_state(config,slug,state)
            print(json.dumps({'project':slug,'event':state['status'],'nodes':state.get('code_nodes'),'schema':state.get('schema_status')}),flush=True)
            done+=1
            if done>=args.max_projects:break

if __name__=='__main__':main()
