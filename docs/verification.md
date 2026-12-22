# Initial packaging verification — 2026-12-22

Verified from the separate Symbroute source tree before publication:

- Both Docker targets built successfully: Rust-only API and Python AST importer.
  Cargo used the checked-in lockfile. The upstream extractor was fetched from
  its pinned public Git commit rather than copied from a private installation.
- Python source compiled and Docker Compose configuration validated.
- The actual renamed Rust executable passed the disposable-database black-box
  suite: MCP initialization, auth/host/origin/protocol validation, scoped handles,
  exact lookup without embedding, files-only output/dedup/empty filters, LRU
  eviction, single-flight, malformed model output/outage, graph paths, refresh,
  stale-data refusal and SQL fallback.
- A two-file synthetic Python project was indexed through the actual upstream
  AST extractor and local embedding service into an independent test database:
  four nodes/vectors and five edges. Both exact and semantic files-only retrieval
  returned the expected auth.py path through the Rust-only API image.
- Native stdio proxy initialization reported Symbroute 0.1.0; its renamed search
  tool returned the expected files-only output.
- Public text files were reviewed for production host names, deployment paths,
  private key markers and known credential formats. No private source snapshots,
  credentials or deployment reports are included. This review is not a guarantee
  that every possible secret format is detectable.
- Temporary test containers, index volume and generated test credentials were
  removed. The existing production search service was not switched or modified.

The GitHub Actions workflow is configured to repeat build and disposable-database
checks after publication; it has not yet run on GitHub at packaging time.


## Schema search verification (0.2.0)

Both updated Docker targets built with locked Cargo dependencies. The previous
native MCP black-box suite passed. New tests created disposable source/index
PostgreSQL databases and a role without SELECT on application tables. Catalog
extraction succeeded while access to application rows failed; sentinel strings
from row values, defaults, comments and routine bodies never appeared in the
snapshot or index. Tested tables/views, columns, PK/FK constraints and indexes,
static SQL literal references with source-comment exclusion, scoped exact/semantic
retrieval, mixed results, brief handles and file-only code projection. Repeated
code imports preserved schema nodes/metadata; schema refresh removed a dropped
table and its edges. No dangling endpoints remained. Undirected graph paths retain
the stored edge direction and expose traversal_from/traversal_to separately.

These checks establish functional behavior and data selection boundaries, not
exhaustive SQL parsing coverage or general semantic relevance across databases.
