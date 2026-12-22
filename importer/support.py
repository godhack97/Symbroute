"""Database and embedding primitives for the importer and integration tests."""
import math, os, re
from contextlib import contextmanager
from pathlib import Path
import httpx, psycopg
from psycopg.rows import dict_row

@contextmanager
def db():
    with psycopg.connect(os.environ['DATABASE_URL'], row_factory=dict_row) as conn:
        yield conn

def initialize():
    with db() as conn:
        conn.execute(Path(os.environ.get('SYMBROUTE_SCHEMA_PATH','/service/schema.sql')).read_text())

def scope(project):
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._/-]{0,119}',project):
        raise ValueError('Use an explicit project slug')
    return project

_secret=re.compile(r'(?i)-----BEGIN .*PRIVATE KEY|\bBearer\s+\S{16,}|\beyJ[A-Za-z0-9_-]{20,}\.|(?:sk-|ghp_|github_pat_)[A-Za-z0-9_-]{20,}|(?:password|passwd|secret|api[_-]?key|token)\s*[:=]\s*[\'\"]?[^\s\'\"]{8,}')
def safe_text(text):
    if _secret.search(text):
        raise ValueError('Possible credential in index metadata')
    return text

def vector(values):
    values=[float(v) for v in values]
    if len(values)!=384 or not all(math.isfinite(v) for v in values) or sum(v*v for v in values)==0:
        raise ValueError('Expected a finite nonzero 384-dimensional vector')
    return '['+','.join(str(v) for v in values)+']'

def embed(texts):
    with httpx.Client(timeout=120) as client:
        response=client.post(os.environ['EMBED_URL'],json={'inputs':['passage: '+t for t in texts],'truncate':True})
        response.raise_for_status()
        rows=response.json()
    if not isinstance(rows,list) or len(rows)!=len(texts):
        raise ValueError('Invalid embedding batch size')
    for row in rows: vector(row)
    return rows
