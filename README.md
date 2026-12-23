# Symbroute

Compact structural and semantic code search for AI coding agents, served over MCP.

Find a file first, fetch symbol details when needed, then follow dependencies.
Symbroute combines a Rust search service, PostgreSQL/pgvector and local multilingual
embeddings. Its optional Python importer uses the upstream Graphify AST extractor.

## Why it exists

Large search dumps consume context before an agent knows which file matters.
Symbroute offers three levels of output from the same structural search:

| `detail` | Output | Typical use |
|---|---|---|
| `files` | Unique source paths | Locate relevant files |
| `brief` (default) | Paths, short node handles, lines, symbols | Navigate to definitions |
| `full` | Full indexed node metadata | Inspect structural context |

```json
{
  "project": "example",
  "query": "Google authentication",
  "detail": "files",
  "limit": 5
}
```

```json
{"via":"semantic","files":["src/auth/google.ts","src/routes/login.ts"]}
```

Examples are illustrative. This indexes code structure, not every line or every
file. `files` projects up to `limit` matched nodes to unique paths; it may return
fewer files and omits nodes without a source path. Use ripgrep for exhaustive
literal searches, including files that have no extracted symbols.

## Quick start

Requires Docker Compose v2 with BuildKit, Python 3 for credential setup, and enough
RAM for PostgreSQL and a local CPU embedding model. The first build/model download
needs Internet access; search and embedding inference run locally afterward.

```sh
git clone https://github.com/godhack97/symbroute.git
cd symbroute
python3 scripts/init_env.py
```

Edit `.env`: set `SYMBROUTE_PROJECT` to a project slug and `SYMBROUTE_SOURCE` to the
absolute path of your source checkout. The default indexes `./workspace` instead;
you can copy a small source tree there. Credentials are generated locally, written
with mode 0600, and never printed. Do not commit `.env`.

```sh
docker compose up -d --build
docker compose --profile tools run --rm --build importer
```

The API listens at `http://127.0.0.1:7781/mcp`. Index publication is transactional;
existing results are replaced only after extraction and embedding succeed. Run
the importer again after source changes. The API detects published revisions in
about two seconds plus reload time. Indexing uses structural extraction only,
without an LLM enrichment pass or external LLM API key.

Model: `intfloat/multilingual-e5-small`, 384 dimensions, revision
`614241f622f53c4eeff9890bdc4f31cfecc418b3`. Imports use `passage:`; queries use
`query:`. Changing the model requires rebuilding vectors and restarting the API.

## Connect an MCP client

The easiest local connection keeps the API key inside its container:

```json
{
  "mcpServers": {
    "symbroute": {
      "command": "docker",
      "args": ["compose", "-f", "/absolute/path/to/symbroute/compose.yml", "exec", "-T", "api", "symbroute", "--stdio-proxy"]
    }
  }
}
```

The native stdio proxy forwards JSON-RPC to the HTTP endpoint using its environment
key. For a remote machine, run that command through an existing SSH connection.
Streamable HTTP clients may connect directly with `Authorization: Bearer <key>`.
A connector is not automatically registered in an existing assistant session.

## Tools

- `symbroute_projects`: list indexed projects and counts.
- `symbroute_context`: index freshness, provenance and structural hubs.
- `symbroute_search`: exact or semantic search, with compact output.
- `symbroute_get`: fetch indexed metadata by node ID or short handle.
- `symbroute_neighbors`: incoming/outgoing relations with confidence metadata.
- `symbroute_path`: an undirected dependency path, up to eight hops.

`scope="all"` searches code and database structure;
`scope="code"` and `scope="schema"` restrict the domain. For semantic `all` queries, eligible code
and schema candidates alternate within the total result limit, starting with code;
exact matches retain exact-only behavior. Schema diversity groups by table. `detail="files"` always
searches code and rejects `scope="schema"`. Brief results add `schema` rows
`[handle, object_type, qualified_name]` when database objects are found.

All six tools are read-only. Project is always explicit; handles are interpreted
inside that project. Edges may be inferred by the extractor; they are evidence of
structure, not a proof of runtime behavior. Agent memory is outside this service.

Search arguments:

```text
project, query, limit=5, mode="auto", detail="brief",
cache=true, path="", diverse=true, scope="all"
```

`auto` resolves exact symbols/paths without calling the model, otherwise performs
semantic/identifier retrieval. `exact` never calls the model; `semantic` forces it.
`path="src/auth/"` restricts the source prefix. `diverse=true` selects different
files for semantic results; false allows multiple nodes in a file. `cache=false`
bypasses the query-vector cache. Limits are clamped to 1–30 matched nodes.

Brief output groups `[handle,line,symbol]` rows by source path. Use a handle with
get/neighbors/path for progressive detail. `full` returns indexed metadata, not
the entire source file; read the source checkout for surrounding implementation.

## Runtime and limits

The API uses Tokio/Axum, a PostgreSQL pool of up to eight connections, native
float32 cosine ranking, identifier-token retrieval and rank fusion. Small project
snapshots live in RAM; oversized projects fall back to scoped SQL. Snapshots have
an estimated 96MiB total budget, a 30,000-node project cap, and a sixteen-project
cache. Query vectors use a 512-entry LRU with concurrent single-flight computation.
Cached vectors are ranked against the current snapshot, not cached search results.

Revision polling defaults to two seconds. If DB verification fails for thirty
seconds, the API refuses stale data. New queries fail explicitly on model errors;
valid cached query vectors can still be searched. Defaults are workload-specific,
not universal throughput or memory guarantees.

## Deployment and access

This is a trusted-operator service. A bearer-key holder can choose any indexed
project; project filters are not customer authorization. Source paths and graph
metadata can disclose code information. Mount a curated source tree and keep
credentials out of code. The credential detector is a heuristic, not a secret
scanner or a guarantee that indexed metadata is safe to publish.

Compose binds only loopback and publishes no database/model ports. For remote
HTTP, terminate TLS in your proxy, preserve a permitted Host, set
`SYMBROUTE_ALLOWED_HOSTS`, and set exact comma-separated
`SYMBROUTE_ALLOWED_ORIGINS` for browser clients. An Origin header is rejected unless
explicitly allowed; non-browser requests without Origin are supported. Defaults
allow `localhost`, `127.0.0.1`, and the Compose hostname `api`.

Back up the `database` volume with your standard PostgreSQL backup procedure and
test restoration. `docker compose down` preserves named volumes; `down -v` deletes
the database, model cache and extractor output. No automatic backup or scheduling
is installed on the host by this repository.

## Development and verification

```sh
cargo check --locked
python3 -m compileall -q importer scripts tests
# Disposable DB integration suite: requires the local stack and importer image.
docker compose --profile tools run --rm --build --entrypoint python importer /service/tests/blackbox.py
```

The integration suite runs the actual Rust executable with a fake embedding
server and a disposable database. It covers MCP transport/auth, project scoping,
files projection, exact model bypass, cache eviction and single-flight, malformed
model responses, graph paths, refresh, stale refusal and SQL fallback. Its database
role must be allowed to create/drop temporary databases; the sample Compose role
has that permission. Do not run it with production credentials.

## Measurements

On one 331-file deployment, the prior adapter produced these tool-text totals
for seven fixed queries using `o200k_base`:

| Output | Tokens |
|---|---:|
| Paths only (`files`) | 247 |
| Compact symbols (`brief`) | 828 |
| ripgrep filenames | 508 |
| All ripgrep matching lines | 16,657 |

The formats contain different information. These are historical adapter results,
not a portable guarantee or a complete agent-task token comparison. Whole-task
savings need an end-to-end benchmark including later code reads and reasoning.
The Rust adapter measured about 1ms for exact lookup, 3–4ms for cached semantic
queries, and 15–18ms with new embeddings, on that server. Fresh semantic retrieval
was slower than ripgrep's 8–11ms. See [measurement notes](docs/measurements.md).

## Origins and license

Symbroute is an independently maintained service, developed from our custom
Graphify-backed search adapter. It is not a Graphify Labs product. The search
runtime and MCP interface are Rust; the optional AST importer uses
[Graphify](https://github.com/Graphify-Labs/graphify) at pinned commit
`2229fd5871a460d383406b889fe3ba1f7108a418`. Upstream source is not vendored or renamed.

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE). Dependency and model
licenses remain their respective owners'.


## PostgreSQL schema search (0.2)

Index database structure alongside code, without ingesting application rows.
The extractor reads fixed PostgreSQL catalog queries in a read-only repeatable-read
transaction. It records tables/views, columns and types/nullability, declared
keys/constraints, index column metadata, and routine signatures. It deliberately
omits row values, defaults, check/index expressions, comments, view definitions,
routine bodies and sample records. This is not a database backup or live SQL tool.

Add these settings to your local `.env` for the importer:

```dotenv
SOURCE_DATABASE_URL=postgresql://catalog_reader:REPLACE_WITH_PASSWORD@database-host/project
SYMBROUTE_SOURCE_SCHEMAS=public
SYMBROUTE_DATABASE=main
```

Use a dedicated source account with CONNECT and catalog visibility, without SELECT
on application tables. Supply TLS options in its DSN when appropriate. The source
DSN is used by the importer, not required by the API. Only explicitly allowed schema
names are read. Column names may themselves reveal implementation details; this
metadata index remains subject to your project's access policy.

```sh
# First index code, then metadata and static SQL references.
docker compose --profile tools run --rm --build importer
docker compose --profile tools run --rm importer python schema_index.py
```

Alternatively set `SYMBROUTE_SCHEMA_JSON` to an offline catalog snapshot path
accessible inside the importer. Its format is the JSON output of
`importer/catalog.sql`; capture it inside a read-only transaction. Only use trusted
snapshots. Mount it explicitly read-only; it is not included in this repository.

```json
{"project":"example","query":"user authentication","scope":"all","detail":"brief"}
```

Use `scope="schema", mode="exact"` with `public.users` or `users` to get table
metadata, then get/neighbors/path to inspect columns, foreign keys and referencing
code files. FK edges are marked `declared` from catalog metadata. Code-to-table
links are marked `inferred` from static SQL literals parsed out of JS/TS/Python
syntax trees (or SQL files); comments are skipped. These links do not prove runtime
execution. Dynamic SQL, ORM-generated queries, CTE shadowing, external database
selection and quoted/escaped string composition can be missing or ambiguous.
Never treat inferred references as an exhaustive usage audit.

Run schema import again after DDL or code changes. Publication replaces only that
project/database's schema nodes, deletes obsolete relations, and advances index
freshness atomically. Code import preserves schema nodes and live cross-domain
edges. Inferred references should be rebuilt after code import. There is no
automatic CDC or live-row freshness guarantee. Existing rows remain authoritative
in the source database; this service does not answer live account/session status.

Integration verification (no real application records required):

```sh
docker compose --profile tools run --rm --build --entrypoint python importer /service/tests/schema_checks.py
```

The test uses temporary source/index databases, a source account that cannot read
application rows, and sentinel values in rows/defaults/comments/routine bodies.
It checks that none reach the index, plus catalog relationships, code links,
scoped search, dropped-object cleanup and preservation across repeated imports.


## Central indexes for multiple projects (0.3)

The optional [central queue](fleet/README.md) collects approved source trees over
existing SSH aliases and runs all extraction, embedding and searches on one server.
A private per-project registry exposes pending, running, ready and blocked states.
Use `symbroute_projects(query="example.com")` to find a canonical project or domain
alias; default brief output keeps the list compact. Full detail adds provenance.

The worker is serial and resource limited. Source collection skips credentials,
media, dependencies and CMS cores, validates snapshot integrity and preserves the
previous index on failure. PHP and Node MySQL exporters and a Docker PostgreSQL
export mode send catalog metadata without copying source passwords. Large CMS
schemas can use compact table cards with their columns/keys inside full metadata.
Initial vectorization runs in the background; a registered project is not searchable
until its code or schema index has been published. Queue state is separate from
published index freshness, and live database row values are never synchronized.
