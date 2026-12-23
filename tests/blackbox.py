"""Exercise the Rust executable itself, not Python's implementation, on a disposable DB."""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
import collections,json,os,socket,subprocess,tempfile,threading,time,uuid
import httpx,psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict,make_conninfo
from psycopg.types.json import Jsonb
import support as app
import logging
logging.getLogger("httpx").setLevel(logging.WARNING)

original=os.environ['DATABASE_URL']; dbname='rust_test_'+uuid.uuid4().hex[:12]
opts=conninfo_to_dict(original);opts['dbname']=dbname;dsn=make_conninfo(**opts)
vector=[1.0]+[0.0]*383;calls=collections.Counter();guard=threading.Lock()
class FakeModel(BaseHTTPRequestHandler):
 def do_POST(self):
  q=json.loads(self.rfile.read(int(self.headers['Content-Length'])))['inputs'][0].removeprefix('query: ')
  with guard:calls[q]+=1
  if q=='model-unavailable':self.send_response(503);self.end_headers();return
  if q=='parallel-query':time.sleep(.03)
  payload=[[0.0]*383] if q=='bad-dimension' else [] if q=='bad-count' else [[0.0]*384] if q=='bad-zero' else [vector]
  self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(json.dumps(payload).encode())
 def log_message(self,*args):pass
fake=ThreadingHTTPServer(('127.0.0.1',0),FakeModel);threading.Thread(target=fake.serve_forever,daemon=True).start()
sock=socket.socket();sock.bind(('127.0.0.1',0));port=sock.getsockname()[1];sock.close()
headers={'Authorization':'Bearer '+os.environ['SYMBROUTE_API_KEY'],'Accept':'application/json, text/event-stream','MCP-Protocol-Version':'2025-03-26'}
client=httpx.Client(timeout=25,headers=headers);url=f'http://127.0.0.1:{port}/mcp';process=None
work=tempfile.TemporaryDirectory();log=open(Path(work.name)/'server.log','wb')
with psycopg.connect(original,autocommit=True) as conn:conn.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(dbname)))
def start(limit='30000'):
 global process
 env={**os.environ,'DATABASE_URL':dsn,'EMBED_URL':f'http://127.0.0.1:{fake.server_port}/embed','SYMBROUTE_PORT':str(port),'SYMBROUTE_MAX_STALE_MS':'500','SYMBROUTE_REFRESH_MS':'50','SYMBROUTE_SNAPSHOT_MAX_NODES':limit}
 process=subprocess.Popen(['/usr/local/bin/symbroute'],env=env,stdout=log,stderr=log)
 deadline=time.monotonic()+15
 while time.monotonic()<deadline:
  if process.poll() is not None:raise AssertionError(Path(work.name,'server.log').read_text())
  try:
   if httpx.post(url,timeout=.3).status_code==401:return
  except httpx.TransportError:pass
  time.sleep(.05)
 raise TimeoutError('Rust startup')
def rpc(method,params,id=1):
 r=client.post(url,json={'jsonrpc':'2.0','id':id,'method':method,'params':params});r.raise_for_status();return r.json()
def call(name,args,error=False):
 r=rpc('tools/call',{'name':name,'arguments':args})['result']
 if error:assert r.get('isError'),r;return r
 assert not r.get('isError'),r
 return json.loads(r['content'][0]['text'])
def search(project,query,**kw):return call('symbroute_search',{'project':project,'query':query,'detail':'full',**kw})
try:
 os.environ['DATABASE_URL']=dsn;app.initialize()
 with app.db() as c:
  for p,id,title in [('alpha','code:shared','Login()'),('alpha','code:helper','Helper()'),('alpha','code:end','End()'),('alpha','code:isolated','Standalone()'),('beta','code:shared','Payment()')]:
   c.execute("INSERT INTO items(project,id,kind,title,body,attrs,fingerprint,embedding) VALUES(%s,%s,'code',%s,%s,%s,'fixture',%s::vector)",(p,id,title,title,Jsonb({'source_file':p+'.js','source_location':'L1'}),app.vector(vector)))
  c.execute("INSERT INTO items(project,id,kind,title,body,fingerprint,embedding) VALUES('alpha','memory:hidden','decision','Private agent note','not code','fixture',%s::vector)",(app.vector(vector),))
  c.execute("INSERT INTO sync_state(project) VALUES('alpha'),('beta')")
  c.execute("INSERT INTO edges VALUES('alpha','code:shared','code:helper','calls','{}'),('alpha','code:helper','code:end','calls','{}')")
 start()
 init=rpc('initialize',{'protocolVersion':'2025-03-26','capabilities':{},'clientInfo':{'name':'rust-test','version':'1'}})['result'];assert init['protocolVersion']=='2025-03-26'
 tools=rpc('tools/list',{})['result']['tools'];assert len(tools)==6 and all(t['annotations']['readOnlyHint'] for t in tools)
 with app.db() as c:c.execute("INSERT INTO project_registry(project,status) VALUES('pending-fixture','{\"status\":\"pending\"}')")
 projects=call('symbroute_projects',{})['projects']
 assert any(p['project']=='pending-fixture' and p['items']==0 and p['state']['status']=='pending' for p in projects)
 with app.db() as c:c.execute("UPDATE project_registry SET settings='{\"domains\":[\"alias.example.test\"]}' WHERE project='pending-fixture'")
 filtered=call('symbroute_projects',{'query':'alias.example'})['projects'];assert len(filtered)==1 and filtered[0]['project']=='pending-fixture' and 'source' not in filtered[0]
 assert call('symbroute_projects',{'query':'pending','detail':'full'})['projects'][0]['source']['domains']==['alias.example.test']
 assert rpc('initialize',{})['error']['code']==-32602
 assert client.post(url,headers={'Host':'evil.example'},json={}).status_code==421
 assert client.post(url,headers={'Origin':'https://evil.example'},json={}).status_code==403
 assert client.post(url,headers={'MCP-Protocol-Version':'unsupported'},json={}).status_code==400
 assert client.post(url,headers={'Accept':'application/json'},json={}).status_code==406
 assert client.post(url,content='{',headers={'Content-Type':'application/json'}).json()['error']['code']==-32700
 assert client.get(url).status_code==405
 assert client.post(url,json={'jsonrpc':'2.0','method':'notifications/initialized'}).status_code==202
 print('PASS native MCP initialization, auth/host/origin/protocol/transport checks',flush=True)
 exact=search('alpha','Login');assert exact['mode']=='exact' and not calls
 handle=exact['results'][0]['handle']
 assert call('symbroute_get',{'project':'alpha','id':handle})['item']['title']=='Login()'
 assert call('symbroute_get',{'project':'beta','id':handle})['item']['title']=='Payment()'
 assert call('symbroute_get',{'project':'alpha','id':'memory:hidden'})['item'] is None
 assert not search('alpha','Login',path='beta.js')['results']
 assert search('alpha','Login',detail='files')=={'via':'exact','files':['alpha.js']}
 assert search('beta','Payment',detail='files')['files']==['beta.js']
 assert search('alpha','Login',detail='files',path='beta.js')['files']==[]
 assert search('alpha','unknown-symbol',mode='exact',detail='files')['files']==[]
 assert not calls
 print('PASS Rust exact lookup bypasses model; scoped handles/source filters/non-code exclusion',flush=True)
 first=search('alpha','sign in');second=search('beta','sign in')
 assert first['mode']=='semantic' and second['mode']=='cached' and calls['sign in']==1
 assert second['results'][0]['title']=='Payment()'
 assert len(search('alpha','sign in',diverse=False)['results'])==4
 assert search('alpha','sign in',detail='files',diverse=False)['files']==['alpha.js']
 with ThreadPoolExecutor(max_workers=8) as executor:
  results=list(executor.map(lambda _:search('alpha','parallel-query'),range(8)))
 assert calls['parallel-query']==1
 assert sum(r['mode']=='semantic' for r in results)==1
 for q in ['model-unavailable','bad-dimension','bad-count','bad-zero']:call('symbroute_search',{'project':'alpha','query':q},error=True)
 assert search('alpha','sign in')['mode']=='cached'
 for i in range(515):search('alpha','bounded-'+str(i))
 prior=calls['sign in'];search('alpha','sign in');assert calls['sign in']==prior+1
 print('PASS Rust bounded embedding LRU, single-flight, malformed model responses and outage',flush=True)
 path=call('symbroute_path',{'project':'alpha','source':handle,'target':'code:end'});assert path['found'] and len(path['path'])==3
 assert not call('symbroute_path',{'project':'alpha','source':handle,'target':'code:end','max_depth':1})['found']
 assert call('symbroute_path',{'project':'alpha','source':'code:isolated','target':'code:isolated'})['found']
 assert not call('symbroute_path',{'project':'beta','source':handle,'target':'code:end'})['found']
 assert call('symbroute_neighbors',{'project':'alpha','id':handle})['edges']
 with app.db() as c:
  c.execute("UPDATE items SET title='UpdatedLogin()',attrs=%s WHERE project='alpha' AND id='code:shared'",(Jsonb({'source_file':'new-alpha.js','source_location':'L9'}),))
  c.execute("UPDATE sync_state SET updated_at=clock_timestamp() WHERE project='alpha'")
 deadline=time.monotonic()+5
 while time.monotonic()<deadline:
  if search('alpha','UpdatedLogin',mode='exact')['results']:break
  time.sleep(.05)
 assert search('alpha','UpdatedLogin',mode='exact')['results'][0]['attrs']['source_file']=='new-alpha.js'
 print('PASS Rust dependency paths, isolated node path and background revision refresh',flush=True)
 with psycopg.connect(original,autocommit=True) as c:
  c.execute(sql.SQL('ALTER DATABASE {} ALLOW_CONNECTIONS false').format(sql.Identifier(dbname)))
  c.execute('SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s',(dbname,))
 time.sleep(.8)
 call('symbroute_search',{'project':'alpha','query':'UpdatedLogin'},error=True)
 print('PASS Rust refuses stale cache when DB verification fails',flush=True)
 process.terminate();process.wait(timeout=10);process=None
 with psycopg.connect(original,autocommit=True) as c:c.execute(sql.SQL('ALTER DATABASE {} ALLOW_CONNECTIONS true').format(sql.Identifier(dbname)))
 start('1')
 before=sum(calls.values());assert search('alpha','UpdatedLogin',mode='exact')['results'];assert sum(calls.values())==before
 assert search('alpha','UpdatedLogin',mode='exact',detail='files')['files']==['new-alpha.js']
 assert search('alpha','another search',mode='semantic',cache=False,path='new-alpha.js')['results'][0]['id']=='code:shared'
 print('PASS Rust oversized-project exact and semantic SQL fallback',flush=True)
finally:
 if process and process.poll() is None:process.terminate();process.wait(timeout=10)
 os.environ['DATABASE_URL']=original
 fake.shutdown();client.close();log.close()
 with psycopg.connect(original,autocommit=True) as c:c.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(dbname)))
 work.cleanup()
print('PASS Rust black-box suite; temporary DB and processes removed')
