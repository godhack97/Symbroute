CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS items (
 project text NOT NULL, id text NOT NULL, kind text NOT NULL,
 title text NOT NULL, body text NOT NULL DEFAULT '', attrs jsonb NOT NULL DEFAULT '{}',
 status text NOT NULL DEFAULT 'active', version integer NOT NULL DEFAULT 1,
 fingerprint text NOT NULL, embedding vector(384),
 updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(project,id)
);
CREATE INDEX IF NOT EXISTS items_vector ON items USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS items_scope ON items(project,status,kind);
CREATE INDEX IF NOT EXISTS items_text ON items USING gin(to_tsvector('simple',title || ' ' || body));
CREATE TABLE IF NOT EXISTS edges (
 project text NOT NULL, source text NOT NULL, target text NOT NULL,
 relation text NOT NULL, attrs jsonb NOT NULL DEFAULT '{}',
 PRIMARY KEY(project,source,target,relation)
);
CREATE INDEX IF NOT EXISTS edges_target ON edges(project,target);
CREATE TABLE IF NOT EXISTS sync_state (
 project text PRIMARY KEY, updated_at timestamptz NOT NULL DEFAULT now(),
 details jsonb NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS embedding_cache (
 fingerprint text PRIMARY KEY, embedding vector(384) NOT NULL
);
CREATE TABLE IF NOT EXISTS project_registry (
 project text PRIMARY KEY, settings jsonb NOT NULL DEFAULT '{}',
 status jsonb NOT NULL DEFAULT '{}', updated_at timestamptz NOT NULL DEFAULT now()
);
