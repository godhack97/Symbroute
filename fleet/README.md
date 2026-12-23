# Central project queue

An optional root-operated Linux service collects approved project source trees
through existing SSH aliases, then indexes them on one server. It uses the same
Rust API, PostgreSQL/pgvector database and local model for all projects. Namespaces
are separated by explicit project slugs; this is a trusted-operator service, not
customer access control. No search agent needs to walk remote files for each query.

## Setup

1. Start the regular Symbroute API, index DB and embedder. Build the importer image.
2. Install this directory at `/srv/symbroute/fleet`, keeping it root-owned and mode
   0700. Copy `projects.example.json` to `projects.json` and edit the approved roots,
   existing SSH aliases and runtime container names. Keep the real registry private.
3. Set `runtime.env_file` to a root-only file containing the index DATABASE_URL,
   EMBED_URL and SYMBROUTE_API_KEY. It must not contain source database credentials.
4. Ensure root can reach each existing SSH alias with BatchMode and strict host-key
   checking. The service never disables host-key checks or copies private keys.
   Verify the actual host, source root and domain mapping before enrollment.
5. Copy `symbroute-fleet.service` and `.timer` to `/etc/systemd/system/`, then:

```sh
python3 /srv/symbroute/fleet/manager.py --register
systemctl daemon-reload
systemctl enable --now symbroute-fleet.timer
systemctl start --no-block symbroute-fleet.service
```

The runtime schema must already contain `project_registry` (created by API startup).
The registry uses one logical project namespace per source tree, not one database
server per site. Domain aliases should share one canonical project entry when their
resolved source root is the same. External jobs may keep an existing project current
with `external_sync=true`; the fleet will list it without rebuilding it.

```sh
python3 /srv/symbroute/fleet/manager.py --status
python3 /srv/symbroute/fleet/manager.py --project example.com --force
```

One queue lock prevents concurrent workers. A manual command returns immediately
if the queue is already running. A pass handles due projects serially; failures do
not stop other projects. Pending projects, running/ready states and failures are
visible through `symbroute_projects`. `query` filters canonical names or domain
aliases; default brief output omits hashes and detailed provenance. Use full only
for diagnostics. First indexing can take substantially longer than later refreshes.

The example refresh period is thirty minutes after a successful pass for each
project. The timer checks for due work every two minutes. Actual freshness includes
queue wait, collection and indexing time; this is not a real-time filesystem watcher.
Configuration changes bypass the normal delay. The existing active search index
survives a failed transfer or import, with its earlier freshness timestamp.

For a local service distributed as an archived release, an optional root-owned
adapter can prepare a dedicated source mirror before collection. Set
`prepare_source` to an argv array with an absolute executable path, for example
`["/usr/bin/python3", "/srv/symbroute/prepare-service-source.py"]`, and `alias=local`.
The adapter runs without a shell, has a two-minute timeout, and its output is not
published. It must validate the release, reject unsafe archive members, exclude
credentials, and atomically update only its dedicated mirror. A failed adapter
leaves the previous index untouched. The private registry is trusted root-only
configuration; this hook is never exposed through MCP.

## Source collection boundaries

The collector runs standard-library Python 2.7 or 3 on the source host and streams
a bounded tar.gz without writing files there. Extraction on the index server rejects
traversal, links, duplicate paths and mismatched file digests/counts. Snapshot
publication preserves the prior source on importer failure.

The default budget is 12,000 selected files, 100MiB total, and 1MiB per file. Limits
are configurable per project. The queue checks central free disk before starting
another import. Large individual files are omitted; reaching aggregate limits
fails the transfer instead of silently publishing a truncated project.

Only selected source extensions are copied. .env, known credential/configuration
files, private keys, uploads, caches, dependency trees, generated build outputs,
SQL dumps and symlinks are excluded. For Bitrix, core modules are excluded; project
source, local/, custom php_interface/templates/components remain. Standard Bitrix
and Aspro component namespaces are skipped. This is a curated source index, not
an exhaustive copy of the running website or its vendor/framework implementation.
Static/symbol-less selected files receive file landmarks so path search still works.

Credential detection is heuristic. Source files can contain arbitrary hardcoded
secrets or business data; mount only approved source trees and review collection
policy for each deployment. Snapshots/import logs remain private on the central
server and must never be published with this package. The registry does not prove
that a working tree equals the deployed image, or that a historical domain is live.

## Source schema modes

- `none`: code-only project, no automatic source DB discovery.
- `php`: Bitrix/WordPress catalog export. PHP tokenizes literal configuration values
  without including or executing the site's configuration. A PHP CLI with PDO MySQL
  is selected from existing installations; no source-host packages are installed.
- `node_mysql`: execute the read-only exporter inside an existing source application
  container. Set `schema_container` and the application's `schema_package` path.
  It uses that application's installed mysql2 driver and DATABASE_* / DB_* settings.
- `docker_postgres`: execute fixed catalog SQL with psql inside an existing source
  DB container, using its local POSTGRES_USER / POSTGRES_DB. Set schema_container.
  The operator installation must include importer/catalog.sql in the parent project
  tree, or the same query file at `/srv/symbroute/catalog.sql`.

All schema exports use read-only transactions and return selected catalog fields,
not application rows, defaults, expressions, comments, view definitions or routine
bodies. Source passwords remain in source processes and are not returned or saved.
Only preapproved schema queries execute; this is not an arbitrary SQL endpoint.

Fleet imports use `SYMBROUTE_SCHEMA_GRANULARITY=tables`: column, constraint and index
metadata is stored inside table cards, with declared foreign-key table edges and
inferred static SQL file references. Routine signatures get their own cards. This
avoids turning large CMS schemas into tens of thousands of vector nodes. Direct
standalone schema imports retain the previous `full` granularity by default.

SQL references in JS/TS/Python/PHP strings and SQL files are inferred evidence,
not proof of runtime access. ORM-generated SQL, dynamic SQL, legacy CMS conventions
and ambiguous table names may not be discovered. A schema export failure preserves
the previous schema index and is reported separately from successful code indexing.

## Recovery and verification

Back up the index database and private registry/queue configuration separately.
Source snapshots can be recaptured; restored queue states do not suppress indexing
when the snapshot directory is absent. Do not copy SSH keys or .env into a public
artifact. This package does not install backup jobs automatically.

```sh
python3 tests/fleet_checks.py
python3 tests/php_config_checks.py
```

The first test verifies credential/core/dump/link exclusions, file-digest ordering,
archive traversal rejection and source rollback on failed indexing. The PHP test
verifies configuration is not executed and its password is not printed. Native
MCP tests cover compact project-state listing, alias filters and isolation. Schema
integration tests cover full and table granularity plus schema-data boundaries.

Content-only roots with no selected source files are reported as `no_source_code`;
their media or business data is not substituted for code.
