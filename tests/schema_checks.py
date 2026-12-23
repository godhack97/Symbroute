"""Read-only catalog extraction, no row/default/body leakage, linking and mixed retrieval."""
import json,os,subprocess,tempfile,uuid,socket,time,threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import psycopg,httpx
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict,make_conninfo
import support, schema_index, sync as code_index

original=os.environ['DATABASE_URL'];tag=uuid.uuid4().hex[:12]
source='schema_source_'+tag;target='schema_target_'+tag;role='schema_reader_'+tag
password=uuid.uuid4().hex;sentinel='PRIVATE_ROW_DEFAULT_COMMENT_BODY_'+tag
opts=conninfo_to_dict(original)
def dsn(name,user=None,password=None):
 return make_conninfo(**{**opts,'dbname':name,**({'user':user,'password':password} if user else {})})
class Fake(BaseHTTPRequestHandler):
 def do_POST(self):
  inputs=json.loads(self.rfile.read(int(self.headers['Content-Length'])))['inputs'];inputs=[inputs] if isinstance(inputs,str) else inputs
  payload=json.dumps([[1.0]+[0.0]*383 for _ in inputs]).encode();self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(payload)
 def log_message(self,*a):pass
fake=ThreadingHTTPServer(('127.0.0.1',0),Fake);threading.Thread(target=fake.serve_forever,daemon=True).start()
process=None;work=tempfile.TemporaryDirectory();root=Path(work.name);log=(root/'rust.log').open('wb');client=None
with psycopg.connect(original,autocommit=True) as c:
 for name in [source,target]:c.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
 c.execute(sql.SQL('CREATE ROLE {} LOGIN PASSWORD {}').format(sql.Identifier(role),sql.Literal(password)))
try:
 with psycopg.connect(dsn(source)) as c:
  c.execute("CREATE TABLE users(id integer PRIMARY KEY, login text UNIQUE, password_hash text)")
  c.execute(sql.SQL('ALTER TABLE users ALTER COLUMN password_hash SET DEFAULT {}').format(sql.Literal(sentinel)))
  c.execute(sql.SQL('INSERT INTO users VALUES(1,{}, {})').format(sql.Literal(sentinel),sql.Literal(sentinel)))
  c.execute(sql.SQL('COMMENT ON TABLE users IS {}').format(sql.Literal(sentinel)))
  c.execute('CREATE TABLE sessions(id integer PRIMARY KEY,user_id integer REFERENCES users(id))')
  c.execute('CREATE INDEX user_login ON users(login) WHERE login IS NOT NULL')
  c.execute(sql.SQL('CREATE FUNCTION hidden_body() RETURNS text LANGUAGE sql AS {}').format(sql.Literal('SELECT '+"'"+sentinel+"'")))
  c.execute('CREATE VIEW public_names AS SELECT login FROM users')
 # This role can read catalogs, but cannot read application rows.
 try:
  with psycopg.connect(dsn(source,role,password)) as c:c.execute('SELECT * FROM users')
  raise AssertionError('Source role unexpectedly reads user rows')
 except psycopg.errors.InsufficientPrivilege:pass
 catalog=schema_index.read_catalog(dsn(source,role,password),['public'])
 assert sentinel not in json.dumps(catalog)
 assert len(catalog['tables'])==3 and any(c['name']=='password_hash' for c in catalog['columns'])
 compact,compact_edges,_=schema_index.prepare(catalog,'main','tables')
 assert len(compact)==4 and any(e[2]=='references_table' for e in compact_edges)
 assert all(n[1]=='schema' for n in compact) and sentinel not in json.dumps(compact)
 assert any(n[4].get('columns') and n[4].get('constraints') and n[4].get('indexes') for n in compact)
 assert any(c['type']=='f' for c in catalog['constraints'])
 print('PASS catalog-only source role: metadata visible, user rows/defaults/comments/bodies excluded',flush=True)
 os.environ['DATABASE_URL']=dsn(target);os.environ['EMBED_URL']=f'http://127.0.0.1:{fake.server_port}/embed'
 (root/'auth.js').write_text('''// db.query("SELECT * FROM sessions"); ignored source comment
export function login(name) {
 return db.query(`SELECT id FROM users WHERE login = $1`, [name]);
}
export function updateLogin(name) {
 return db.query("UPDATE users SET login = $1 WHERE id = $2", [name, 1]);
}
''')
 code_index.PROJECT='fixture';code_index.ROOT=root;code_index.OUT=root/'graphify-out'
 code_index.main()
 first=schema_index.publish(catalog,'fixture','main',root)
 assert first['code_reference_edges']==2,first
 with support.db() as c:
  contents=c.execute("SELECT title,body,attrs FROM items WHERE project='fixture' AND kind='schema'").fetchall()
  assert sentinel not in json.dumps(contents)
  assert c.execute("SELECT count(*) AS n FROM edges WHERE project='fixture' AND relation='references_column'").fetchone()['n']==1
  assert not c.execute("SELECT 1 FROM edges WHERE project='fixture' AND target LIKE '%%sessions' AND attrs->>'evidence'='static_sql_literal'").fetchone()
 sock=socket.socket();sock.bind(('127.0.0.1',0));port=sock.getsockname()[1];sock.close()
 process=subprocess.Popen(['/usr/local/bin/symbroute'],env={**os.environ,'SYMBROUTE_PORT':str(port)},stdout=log,stderr=log)
 client=httpx.Client(timeout=30,headers={'Authorization':'Bearer '+os.environ['SYMBROUTE_API_KEY'],'Accept':'application/json, text/event-stream','MCP-Protocol-Version':'2025-03-26'})
 url=f'http://127.0.0.1:{port}/mcp'
 deadline=time.monotonic()+15
 while time.monotonic()<deadline:
  try:
   if client.post(url).status_code==401:break
  except httpx.TransportError:pass
  if process.poll() is not None:raise AssertionError((root/'rust.log').read_text())
  time.sleep(.05)
 def call(name,args):
  r=client.post(url,json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':args}});r.raise_for_status();r=r.json()['result'];assert not r.get('isError'),r;return json.loads(r['content'][0]['text'])
 def search(q,scope='all',**kw):return call('symbroute_search',{'project':'fixture','query':q,'scope':scope,**kw})
 table=search('users','schema',mode='exact',detail='full')['results'][0]
 assert table['kind']=='schema' and table['attrs']['qualified_name']=='public.users'
 assert not search('users','code',mode='exact',detail='full')['results']
 assert search('login','code',mode='exact')['files']
 assert search('user authentication','schema',detail='full')['results']
 mixed=search('user authentication','all',detail='full',limit=5)['results']
 assert {n['kind'] for n in mixed}=={'code','schema'} and len(mixed)<=5
 assert all(n['kind']=='schema' for n in search('user authentication','schema',detail='full')['results'])
 assert search('user authentication',detail='files')['files']==['auth.js']
 full=search('users','schema',mode='exact',detail='brief');assert full['schema'] and not full['files']
 got=call('symbroute_get',{'project':'fixture','id':full['schema'][0][0]});assert got['item']['kind']=='schema'
 neighbors=call('symbroute_neighbors',{'project':'fixture','id':table['id']});assert any(e['attrs'].get('confidence')=='inferred' for e in neighbors['edges'])
 file_id=next(n['id'] for n in neighbors['nodes'] if n['kind']=='code')
 assert call('symbroute_path',{'project':'fixture','source':file_id,'target':table['id']})['found']
 reverse=call('symbroute_path',{'project':'fixture','source':table['id'],'target':file_id})
 assert reverse['found'] and reverse['edges'][0]['source']==file_id and reverse['edges'][0]['target']==table['id']
 print('PASS schema exact/semantic scope, compact schema rows, code-only file output and cross-domain graph path',flush=True)
 with support.db() as c:
  for i in range(140):
   c.execute("INSERT INTO items(project,id,kind,title,attrs,fingerprint,embedding) VALUES('fixture',%s,'code',%s,'{\"source_file\":\"noise.js\"}','noise',%s::vector)",('code:aaa-noise-'+str(i),'Distractor'+str(i)+'()',support.vector([1.0]+[0.0]*383)))
  c.execute("UPDATE sync_state SET updated_at=clock_timestamp() WHERE project='fixture'")
 deadline=time.monotonic()+10
 while time.monotonic()<deadline:
  if search('Distractor0','code',mode='exact',detail='full')['results']:break
  time.sleep(.1)
 crowded=search('user authentication','all',detail='full')['results']
 assert {n['kind'] for n in crowded}=={'code','schema'},'Code candidates crowded out schema'
 print('PASS schema domain survives more than 100 higher/tied code candidates in RAM',flush=True)

 process.terminate();process.wait(timeout=10)
 process=subprocess.Popen(['/usr/local/bin/symbroute'],env={**os.environ,'SYMBROUTE_PORT':str(port),'SYMBROUTE_SNAPSHOT_MAX_NODES':'1'},stdout=log,stderr=log)
 deadline=time.monotonic()+15
 while time.monotonic()<deadline:
  try:
   if client.post(url).status_code==401:break
  except httpx.TransportError:pass
  if process.poll() is not None:raise AssertionError((root/'rust.log').read_text())
  time.sleep(.05)
 assert search('users','schema',mode='exact',detail='full')['results'][0]['kind']=='schema'
 fallback=search('user authentication','schema',mode='semantic',detail='full')['results']
 assert fallback and all(n['kind']=='schema' for n in fallback)
 crowded=search('user authentication','all',mode='semantic',detail='full')['results']
 assert {n['kind'] for n in crowded}=={'code','schema'},'SQL code candidates crowded out schema'
 assert search('login','code',detail='files')['files']==['auth.js']
 print('PASS schema/code exact and semantic retrieval through oversized SQL fallback',flush=True)

 # Code publication must preserve schema objects, references with live endpoints, and schema freshness metadata.
 code_index.main()
 with support.db() as c:
  assert c.execute("SELECT count(*) AS n FROM items WHERE project='fixture' AND kind='schema'").fetchone()['n']==first['nodes']
  assert c.execute("SELECT details->'database_schemas' AS d FROM sync_state WHERE project='fixture'").fetchone()['d']['main']
 second=schema_index.publish(catalog,'fixture','main',root);assert first['nodes']==second['nodes']
 with psycopg.connect(dsn(source)) as c:c.execute('DROP TABLE sessions')
 schema_index.publish(schema_index.read_catalog(dsn(source,role,password),['public']),'fixture','main',root)
 with support.db() as c:
  assert not c.execute("SELECT 1 FROM items WHERE project='fixture' AND kind='schema' AND attrs->>'table'='sessions'").fetchone()
  assert not c.execute("SELECT 1 FROM edges e WHERE project='fixture' AND (NOT EXISTS(SELECT 1 FROM items i WHERE i.project=e.project AND i.id=e.source) OR NOT EXISTS(SELECT 1 FROM items i WHERE i.project=e.project AND i.id=e.target))").fetchone()
 print('PASS repeated code/schema publication preserves domains, removes dropped objects and leaves no dangling edges',flush=True)
finally:
 if client:client.close()
 if process and process.poll() is None:process.terminate();process.wait(timeout=10)
 os.environ['DATABASE_URL']=original;fake.shutdown();log.close()
 with psycopg.connect(original,autocommit=True) as c:
  for name in [source,target]:c.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(name)))
  c.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(role)))
 work.cleanup()
print('PASS schema integration; disposable databases, restricted role and processes removed')
