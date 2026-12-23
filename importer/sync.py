"""Atomic publication of a Graphify snapshot and its vector index."""
import hashlib
import json
import os
import re
import subprocess
import time
from importlib.metadata import version
from collections import defaultdict
from pathlib import Path

from psycopg.types.json import Jsonb
from support import db, embed, initialize, safe_text, scope, vector

PROJECT = scope(os.environ['SYMBROUTE_PROJECT'])
ROOT = Path('/source')
OUT = Path('/data/graphify-out')


def main():
    initialize()
    # Host flock prevents two sync processes from rebuilding concurrently.
    subprocess.run(['graphify','extract',str(ROOT),'--code-only','--force','--no-cluster',
                    '--no-dedup','--max-workers','1','--out',str(OUT.parent)],check=True)
    data = json.loads((OUT/'graph.json').read_text())
    nodes = data['nodes']
    edges = data.get('links',data.get('edges',[]))
    manifest_path=ROOT/'.symbroute-manifest.json'
    manifest=json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    represented={str(n.get('source_file','')).replace(str(ROOT)+'/', '') for n in nodes}
    if manifest:
        # Curated HTML/CSS and symbol-less files must still be discoverable by path.
        for path in sorted(ROOT.rglob('*')):
            if not path.is_file() or path.is_symlink() or path.name.startswith('.'):continue
            source=str(path.relative_to(ROOT))
            if source not in represented:
                nodes.append({'id':'file:'+source,'label':path.name,'source_file':source,'source_location':'L1','type':'file'})
    if not nodes:
        raise RuntimeError('Empty graph; previous index preserved')
    adjacent = defaultdict(list)
    labels = {str(n['id']):str(n.get('label',n['id'])) for n in nodes}
    for edge in edges:
        a,b = str(edge['source']),str(edge['target'])
        relation = str(edge.get('relation','related'))
        adjacent[a].append(relation+' '+labels.get(b,b))
        adjacent[b].append(relation+' '+labels.get(a,a))
    prepared = []
    for node in nodes:
        id = str(node['id'])
        title = str(node.get('label',id))[:240]
        source = str(node.get('source_file','')).replace(str(ROOT)+'/', '')
        location = str(node.get('source_location',''))
        body = f"{title}\nSource: {source} {location}\n"+str(node.get('description',''))[:300]
        body += '\nConnections: '+'; '.join(adjacent[id][:12])[:900]
        try:
            safe_text(title+'\n'+body)
        except ValueError:
            # Do not publish suspicious text, and don't print its contents.
            title = '[redacted sensitive node]'
            body = 'Source: '+source+' '+location
        attrs = {k:v for k,v in node.items() if k not in ('id','label','description')}
        # Only a small metadata allowlist is published via MCP.
        attrs = {k:v for k,v in attrs.items() if k in ('source_file','source_location','type','community','confidence')}
        attrs['source_file'] = source
        fingerprint = hashlib.sha256((title+'\n'+body).encode()).hexdigest()
        prepared.append((id,title,body,attrs,fingerprint))
    fingerprints = list({n[4] for n in prepared})
    with db() as conn:
        cache = {r['fingerprint']:r['embedding'] for r in conn.execute('SELECT fingerprint,embedding::text FROM embedding_cache WHERE fingerprint=ANY(%s)',(fingerprints,)).fetchall()}
    missing = {n[4]:n[1]+'\n'+n[2] for n in prepared if n[4] not in cache}
    pending = list(missing)
    print(f'Graph: {len(nodes)} nodes, {len(edges)} edges; {len(pending)} new embeddings',flush=True)
    for start in range(0,len(pending),8):
        batch = pending[start:start+8]
        embeddings = embed([missing[f][:600] for f in batch])
        with db() as conn:
            for fingerprint,embedding in zip(batch,embeddings):
                cache[fingerprint] = vector(embedding)
                conn.execute('INSERT INTO embedding_cache VALUES(%s,%s::vector) ON CONFLICT DO NOTHING',(fingerprint,cache[fingerprint]))
        time.sleep(min(1,max(0,int(os.environ.get('SYMBROUTE_IMPORT_PAUSE_MS','0'))/1000)))
        if start%200==0:
            print(f'Embedded {min(start+8,len(pending))}/{len(pending)}',flush=True)
    # All embeddings must exist before publishing the replacement code snapshot.
    # Schema nodes belong to their own importer and are preserved here.
    with db() as conn:
        conn.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',(PROJECT,))
        conn.execute("DELETE FROM items WHERE project=%s AND kind='code'",(PROJECT,))
        conn.execute("DELETE FROM edges WHERE project=%s AND source LIKE 'code:%%' AND target LIKE 'code:%%'",(PROJECT,))
        with conn.cursor() as cur:
            cur.executemany('INSERT INTO items(project,id,kind,title,body,attrs,fingerprint,embedding) VALUES(%s,%s,\'code\',%s,%s,%s,%s,%s::vector)',
                [(PROJECT,'code:'+id,title,body,Jsonb(attrs),f,cache[f]) for id,title,body,attrs,f in prepared])
            cur.executemany('INSERT INTO edges VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING',
                [(PROJECT,'code:'+str(e['source']),'code:'+str(e['target']),str(e.get('relation','related')),Jsonb({k:v for k,v in e.items() if k in ('confidence','weight')})) for e in edges])
        conn.execute("DELETE FROM edges e WHERE project=%s AND (NOT EXISTS(SELECT 1 FROM items i WHERE i.project=e.project AND i.id=e.source) OR NOT EXISTS(SELECT 1 FROM items i WHERE i.project=e.project AND i.id=e.target))",(PROJECT,))
        details = {'nodes':len(nodes),'edges':len(edges),'vectors':len(nodes),'graphify_version':version('graphifyy'),
                   'model':'intfloat/multilingual-e5-small','dimensions':384,
                   'source':{'type':'local-mounted-tree','root':'/source',**manifest}}
        conn.execute('INSERT INTO sync_state(project,details) VALUES(%s,%s) ON CONFLICT(project) DO UPDATE SET details=sync_state.details||excluded.details,updated_at=clock_timestamp()', (PROJECT,Jsonb(details)))
    print(json.dumps({'project':PROJECT,'nodes':len(nodes),'edges':len(edges),'vectors':len(nodes)}),flush=True)


if __name__=='__main__':
    import fcntl
    with open('/data/.code-import.lock','w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        main()
