"""Index PostgreSQL catalog metadata and inferred static SQL-to-file references.

Source SQL is fixed catalog SELECTs inside a read-only transaction. No application
rows, defaults, routine bodies, expressions or comments are requested.
"""
import collections,datetime,hashlib,json,os,re,time
from pathlib import Path
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from support import db,embed,initialize,safe_text,scope,vector

CATALOG=Path(__file__).with_name('catalog.sql').read_text()
IDENT=r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_$]*)'
REFERENCE=re.compile(r'\b(?P<op>INSERT\s+INTO|DELETE\s+FROM|UPDATE|FROM|JOIN)\s+(?P<table>'+IDENT+r'(?:\s*\.\s*'+IDENT+r')?)',re.I)

def read_catalog(dsn,schemas):
    if not schemas or any(not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',s) for s in schemas):
        raise ValueError('Use an explicit schema allowlist')
    with psycopg.connect(dsn,row_factory=dict_row,autocommit=True) as conn:
        conn.execute('BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        conn.execute("SELECT set_config('statement_timeout','15000',true)")
        conn.execute("SELECT set_config('symbroute.schemas',%s,true)",(','.join(schemas),))
        result=conn.execute(CATALOG).fetchone()['jsonb_build_object']
        conn.execute('COMMIT')
        return result

def strings(path):
    """Use syntax trees to skip source comments; dynamic table expressions are unsupported."""
    from tree_sitter import Language,Parser
    ext=path.suffix.lower()
    if ext=='.sql':
        yield path.read_text(errors='replace'),0
        return
    if ext in ('.js','.jsx','.mjs','.cjs'):
        import tree_sitter_javascript as lang
        language=lang.language()
    elif ext in ('.ts','.tsx'):
        import tree_sitter_typescript as lang
        language=lang.language_tsx() if ext=='.tsx' else lang.language_typescript()
    elif ext=='.php':
        import tree_sitter_php as lang
        language=lang.language_php()
    elif ext=='.py':
        import tree_sitter_python as lang
        language=lang.language()
    else:return
    source=path.read_bytes(); tree=Parser(Language(language)).parse(source);todo=[tree.root_node]
    while todo:
        node=todo.pop()
        if node.type in ('string','template_string','encapsed_string','heredoc','nowdoc'):
            text=source[node.start_byte:node.end_byte].decode(errors='replace')
            # Keep source-relative offsets; strip only the literal's first delimiter.
            yield text[1:-1],node.start_point.row
        else:todo.extend(reversed(node.children))

def qualified(schema,name):return schema+'.'+name

def references(root,tables,files):
    by_name=collections.defaultdict(list)
    for key in tables:
        by_name[key[1]].append(key)
    output=collections.defaultdict(list)
    for relative,file_id in files.items():
        path=root/relative
        try:
            if path.is_symlink() or not path.is_file() or root.resolve() not in path.resolve().parents or path.stat().st_size>4_000_000:continue
            for text,line in strings(path):
                # Preserve line offsets while blanking SQL comments.
                clean=re.sub(r'/\*.*?\*/|--[^\n]*',lambda m:re.sub(r'[^\n]',' ',m.group()),text,flags=re.S)
                for match in REFERENCE.finditer(clean):
                    parts=re.findall(IDENT,match['table'])
                    parts=[p[1:-1].replace('""','"') if p.startswith('"') else p.lower() for p in parts]
                    candidates=[tuple(parts)] if len(parts)==2 else by_name.get(parts[0],[])
                    if len(candidates)!=1 or candidates[0] not in tables:continue
                    op=match['op'].upper().split()[0]
                    relation={'INSERT':'inserts_into','UPDATE':'updates_table','DELETE':'deletes_from'}.get(op,'reads_table')
                    key=(file_id,tables[candidates[0]],relation)
                    loc={'file':relative,'line':line+1+clean[:match.start()].count('\n')}
                    if loc not in output[key] and len(output[key])<24:output[key].append(loc)
        except (OSError,ValueError):continue
    return [(a,b,relation,{'origin':'schema_index','evidence':'static_sql_literal','confidence':'inferred','locations':locations}) for (a,b,relation),locations in output.items()]

def prepare(catalog,database,granularity="full"):
    if granularity not in ("full","tables"):raise ValueError("Invalid schema granularity")
    engine=catalog.get("engine","PostgreSQL")
    # Explicit field allowlists: ignore extra keys in offline snapshots.
    if catalog.get('format')!=1:raise ValueError('Unsupported catalog snapshot format')
    nodes=[];edges=[];tables={};columns={}
    prefix='db:'+database+':'
    def add(typ,qname,name,attrs,body):
        id=prefix+typ+':'+qname
        attrs={'origin':'schema_index','database':database,'engine':engine,'object_type':typ,'qualified_name':qname,'name':name,**attrs}
        safe_text(qname+'\n'+body)
        fingerprint=hashlib.sha256((qname+'\n'+body).encode()).hexdigest()
        nodes.append((id,'schema',qname,body,attrs,fingerprint));return id
    grouped=collections.defaultdict(list)
    for c in catalog.get('columns',[]):grouped[(c['schema'],c['table'])].append(c)
    for t in catalog.get('tables',[]):
        key=(t['schema'],t['name']);q=qualified(*key)
        cols=[{'name':c['name'],'data_type':c['data_type'],'nullable':bool(c['nullable'])} for c in grouped[key]]
        typ=t.get('type','table')
        if typ not in ('table','view','materialized_view'):raise ValueError('Unknown relation type')
        body=f'{engine} {typ} {q}. Columns: '+', '.join(c['name']+' '+c['data_type'] for c in cols)
        tables[key]=add(typ,q,t['name'],{'schema':t['schema'],'columns':cols},body)
    if granularity=="tables":
        # Keep every selected catalog field in table metadata without exploding
        # a large CMS schema into tens of thousands of redundant vector nodes.
        for id,kind,title,body,attrs,fingerprint in nodes:
            key=(attrs['schema'],attrs['name'])
            attrs['constraints']=[{k:c[k] for k in ('name','type','columns','target_schema','target_table','target_columns') if k in c} for c in catalog.get('constraints',[]) if (c['schema'],c['table'])==key]
            attrs['indexes']=[{k:c[k] for k in ('name','columns','unique','primary','has_expression','has_predicate') if k in c} for c in catalog.get('indexes',[]) if (c['schema'],c['table'])==key]
        for c in catalog.get('constraints',[]):
            src=(c['schema'],c['table']);dst=(c.get('target_schema'),c.get('target_table'))
            if c.get('type')=='f' and src in tables and dst in tables:
                edges.append((tables[src],tables[dst],'references_table',{'origin':'schema_index','evidence':'foreign_key','confidence':'declared','columns':c.get('columns',[]),'target_columns':c.get('target_columns',[])}))
        for r in catalog.get('routines',[]):
            q=qualified(r['schema'],r['name'])+'('+r['arguments']+')'
            add(r['type'],q,r['name'],{k:r[k] for k in ('schema','arguments','returns')},engine+' '+r['type']+' '+q+' returns '+str(r['returns']))
        return nodes,edges,tables
    for key,cols in grouped.items():
        if key not in tables:continue
        for c in cols:
            q=qualified(*key)+'.'+c['name'];attrs={'schema':key[0],'table':key[1],'data_type':c['data_type'],'nullable':bool(c['nullable'])}
            id=add('column',q,c['name'],attrs,f"{engine} column {q}, type {c['data_type']}, nullable {bool(c['nullable'])}.")
            columns[(*key,c['name'])]=id;edges.append((tables[key],id,'has_column',{'origin':'schema_index','evidence':'pg_catalog','confidence':'declared'}))
    for category,typ in [('constraints','constraint'),('indexes','index')]:
        for c in catalog.get(category,[]):
            key=(c['schema'],c['table'])
            if key not in tables:continue
            attrs={k:c[k] for k in ('schema','table','columns','type','target_schema','target_table','target_columns','unique','primary','has_expression','has_predicate') if k in c}
            q=qualified(*key)+'.'+c['name']
            body=f'{engine} {typ} {q}. '+json.dumps(attrs,ensure_ascii=False)
            id=add(typ,q,c['name'],attrs,body);edges.append((tables[key],id,'has_'+typ,{'origin':'schema_index','evidence':'pg_catalog','confidence':'declared'}))
            target=(c.get('target_schema'),c.get('target_table'))
            if typ=='constraint' and c.get('type')=='f' and target in tables:
                edges.append((id,tables[target],'references_table',{'origin':'schema_index','evidence':'foreign_key','confidence':'declared'}))
                for src,dst in zip(c.get('columns',[]),c.get('target_columns',[])):
                    if (*key,src) in columns and (*target,dst) in columns:
                        edges.append((columns[(*key,src)],columns[(*target,dst)],'references_column',{'origin':'schema_index','evidence':'foreign_key','confidence':'declared'}))
    for r in catalog.get('routines',[]):
        q=qualified(r['schema'],r['name'])+'('+r['arguments']+')'
        add(r['type'],q,r['name'],{k:r[k] for k in ('schema','arguments','returns')},engine+' '+r['type']+' '+q+' returns '+str(r['returns']))
    return nodes,edges,tables

def publish(catalog,project,database,root):
    project=scope(project);database=scope(database);initialize()
    nodes,edges,tables=prepare(catalog,database,os.environ.get("SYMBROUTE_SCHEMA_GRANULARITY","full"))
    if not tables:raise ValueError('Empty catalog; previous index preserved')
    with db() as c:
        file_rows=c.execute("SELECT id,title,attrs FROM items WHERE project=%s AND kind='code' AND status='active' AND attrs->>'source_file' IS NOT NULL",(project,)).fetchall()
    files={}
    for row in file_rows:
        source=row['attrs']['source_file']
        if row['title']==Path(source).name:files[source]=row['id']
    refs=references(root,tables,files) if root else []
    edges+=refs
    context=collections.defaultdict(list)
    for a,b,relation,attrs in refs:
        context[b].extend(loc['file'] for loc in attrs['locations'])
    # Nearby source paths help semantic lookup without embedding code or row values.
    enriched=[]
    for id,kind,title,body,attrs,fingerprint in nodes:
        if id in context:
            body='Referenced by code files: '+', '.join(sorted(set(context[id])))+'\n'+body
            fingerprint=hashlib.sha256((title+'\n'+body).encode()).hexdigest()
        enriched.append((id,kind,title,body,attrs,fingerprint))
    nodes=enriched
    fingerprints=list({n[5] for n in nodes})
    with db() as c:cache={r['fingerprint']:r['embedding'] for r in c.execute('SELECT fingerprint,embedding::text FROM embedding_cache WHERE fingerprint=ANY(%s)',(fingerprints,)).fetchall()}
    missing={n[5]:n[2]+'\n'+n[3] for n in nodes if n[5] not in cache};pending=list(missing)
    for start in range(0,len(pending),8):
        batch=pending[start:start+8];values=embed([missing[f][:1800] for f in batch])
        with db() as c:
            for f,v in zip(batch,values):
                cache[f]=vector(v);c.execute('INSERT INTO embedding_cache VALUES(%s,%s::vector) ON CONFLICT DO NOTHING',(f,cache[f]))
        time.sleep(min(1,max(0,int(os.environ.get('SYMBROUTE_IMPORT_PAUSE_MS','0'))/1000)))
    summary={'database':database,'engine':catalog.get('engine','PostgreSQL'),'granularity':os.environ.get('SYMBROUTE_SCHEMA_GRANULARITY','full'),'relations':len(tables),'nodes':len(nodes),'edges':len(edges),'code_reference_edges':len(refs),'captured_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'source':'Catalog metadata only; no application rows/defaults/expressions/comments/routine bodies','schemas':sorted({s for s,t in tables})}
    with db() as c:
        # Shared project lock also serializes the code importer publication.
        c.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',(project,))
        old=[r['id'] for r in c.execute("SELECT id FROM items WHERE project=%s AND kind='schema' AND attrs->>'database'=%s",(project,database))]
        if old:c.execute('DELETE FROM edges WHERE project=%s AND(source=ANY(%s) OR target=ANY(%s))',(project,old,old))
        c.execute("DELETE FROM items WHERE project=%s AND kind='schema' AND attrs->>'database'=%s",(project,database))
        with c.cursor() as cur:
            cur.executemany('INSERT INTO items(project,id,kind,title,body,attrs,fingerprint,embedding) VALUES(%s,%s,%s,%s,%s,%s,%s,%s::vector)',[(project,id,kind,title,body,Jsonb(attrs),f,cache[f]) for id,kind,title,body,attrs,f in nodes])
            # Check code endpoints still exist if code was reindexed while embedding.
            valid={r['id'] for r in c.execute("SELECT id FROM items WHERE project=%s AND status='active' AND kind IN ('code','schema')",(project,))}
            edges=[e for e in edges if e[0] in valid and e[1] in valid]
            cur.executemany('INSERT INTO edges VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING',[(project,a,b,r,Jsonb(attrs)) for a,b,r,attrs in edges])
        c.execute("INSERT INTO sync_state(project,details) VALUES(%s,jsonb_build_object('database_schemas',jsonb_build_object(%s::text,%s::jsonb))) ON CONFLICT(project) DO UPDATE SET updated_at=clock_timestamp(),details=jsonb_set(sync_state.details,'{database_schemas}',coalesce(sync_state.details->'database_schemas','{}'::jsonb)||(excluded.details->'database_schemas'))",(project,database,Jsonb(summary)))
    print(json.dumps(summary,ensure_ascii=False),flush=True);return summary

def main():
    snapshot=os.environ.get('SYMBROUTE_SCHEMA_JSON')
    catalog=json.loads(Path(snapshot).read_text()) if snapshot else read_catalog(os.environ['SOURCE_DATABASE_URL'],os.environ.get('SYMBROUTE_SOURCE_SCHEMAS','public').split(','))
    root=Path(os.environ.get('SYMBROUTE_SOURCE_ROOT','/source'))
    publish(catalog,os.environ['SYMBROUTE_PROJECT'],os.environ.get('SYMBROUTE_DATABASE','main'),root)

if __name__=='__main__':main()
