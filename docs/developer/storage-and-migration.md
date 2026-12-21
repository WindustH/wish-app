# Storage & Migrations

Wish stores durable state in two SQLite databases inside `data_dir` (`wish.sqlite` for sessions/history and `management.sqlite` for the service index, folders, and usage metrics) alongside per-session `resources/` and `shell/` directories.

## Single-writer SQLite engine (`src/storage/`)

`Storage` runs a dedicated SQLite thread behind a 64-slot command queue and a 32 MiB byte-bounded LRU cache serving immutable `Arc<T>` snapshots.

- **Transactions & rehearsals**: Writes execute inside `Storage::transaction(move |tx| ...)` closures on the storage thread, invalidating cached entries only after commit. Read-only transactions (`Storage::rehearse`) run identically and roll back unconditionally without populating the cache.
- **Type safety (`StoredValue::KIND`)**: Stored types in `src/session/persistence.rs` declare fixed `KIND` strings (`wish_core::session::...`); mismatched reads fail with `TypeMismatch`.
- **Lists & position release**: Lists store elements as `(list_key, position)` rows (`schema_version = 4` interns list names in `wish_list_keys`). Queue cancellations shift tail positions (`remove_item`), whereas history pruning zeroes values in place (`release_items`) so entry IDs and history sequences never renumber.
- **History index & vacuuming**: `storage::history_index` maintains structured history filter columns in the same transaction as history writes. Databases open in WAL mode (`NORMAL` sync) with incremental `auto_vacuum`; `Storage::shrink` truncates free trailing pages after session deletion, while `Storage::vacuum` rebuilds after bulk pruning. `Storage::shutdown` performs a `FULL` WAL checkpoint before closing.

## Resources, linked files, and aliases

`src/storage/resources/` manages `data_dir/resources/<session_id>/`:

- Uploaded files are content-addressed by 64-hex SHA-256 ID; model images are normalized into bounded derivative resources (`<= 2048px`, `<= 2 MiB`) leaving originals intact.
- Linked local files (`resources/linked.rs`) hash the canonical host path into an independent ID namespace and read directly from the host file without duplicating bytes or deleting external files.
- Library metadata (`resources/library.rs`, `cleanup.rs`) persists virtual/linked folders, visibility, pin flags, display-only names, and owner-local conversation bookmarks; cleanup protects files referenced by active/standby contexts, queued inputs, and historical `.media-jobs/*.json` (preserving hidden files when any job file is unreadable). The legacy metadata reader only supports cleanup; it never resumes or polls a job.
- Environment aliases (`application/env_aliases.rs`) persist `.env-aliases.json` mapping `$WISH_RESOURCE_ID_*` and `$WISH_SESSION_ID_*` using monotonic, never-recycled uppercase base-36 suffixes (`0`–`9`, `A`–`Z`, `10`, ...). Cross-session messages translate aliases and share immutable resources under `resource_publication` synchronization.

## Startup migration pipeline (`src/migration.rs`)

`server::run` runs `migration::run(&config_path)` once under `.wish.lock` before typed config parsing or `Storage::open`. Runtime code handles only the current schema (`schema_version = 4`, `deny_unknown_fields` on config).

Format 26 and API contract 6 are a hard cut. Start a new installation directly at 26. For existing data, first reach format 25 using the previous release. Normal startup refuses a pre-cutover data directory; the frozen steps below describe historical formats, not runtime compatibility.

1. Drain active work, stop the clients and server, and back up the complete data directory, configuration and executables. Use a separate staging directory on a private filesystem. Do not edit data in place.
2. Run `python3 -B tools/migrate_resources.py DATA CONFIG STAGE DATA` using absolute paths. The fourth argument is the **final** root for path-based link IDs. To rehearse only, use `STAGE` as the last argument and isolate the test instance. Test the resulting catalog, resource availability, cleanup dry runs and an archive restore on a disposable copy.
3. While still stopped, move the old `blobs/`, `archives/`, both SQLite databases including WAL/SHM and `format.json` aside. Install staged `resources/`, `archives/`, both databases, configuration and the format marker as one coordinated change. Keep workspaces, shell files and other unrelated state intact. Never install a live rehearsal snapshot.
4. Switch executables and all clients together, verify health and contract, then allow writes. On failure stop both services and restore data, configuration and binaries together. No old client routes, command aliases or external ZIP conversion at runtime. External references and custom scripts require manual updates.

| Step | Change |
| --- | --- |
| `m0001` | Initialize `tools.mcp = true` across defaults and sessions. |
| `m0002` | Add `web_search` switch (enabled in defaults, off on existing sessions) and seed Codex search if unset. |
| `m0003` | Remove completed legacy tool batch records. |
| `m0004` | Enable incremental `auto_vacuum` on `wish.sqlite` and merge FTS5 tables. |
| `m0005` | Trim stored `last_operation.outcome` payloads in session headers. |
| `m0006` | Remove orphaned unreferenced standby generation lists. |
| `m0007` | Add `tools.skills = true` across defaults and sessions. |
| `m0008` | Enable incremental `auto_vacuum` on `management.sqlite`. |
| `m0009` | Add `tools.sessions = true` across defaults and sessions. |
| `m0010` | Move legacy group records into `management.sqlite` tables. |
| `m0011` | Drop relay limits and `groups` config section. |
| `m0012` | Add `folders` table plus `folder` / `pinned` columns and listing indexes. |
| `m0013` | Strip saved `user-agent: claude-cli/...` headers from `anthropic` preset providers. |
| `m0014` | Add `history_search` and `history_search_delivery = "command"` to `defaults.tools`. |
| `m0015` | Drop retired group tables and schedule cleanup of orphaned group resource directories. |
| `m0016` | Drop retired full-text history search tables, retaining the structured history index. |
| `m0017` | Add the indexed `sessions.parent_id` display relation; existing sessions remain roots unless their descriptor already records a parent. |

## Session hierarchy and removal

`parent_id` groups sessions for browsing, not for granting credentials. The bridge sets `created_by` from the authenticated caller; moving or promoting a session never rewrites it. Public session browsing applies root/all/exact-parent filters before counting and paging. Runtime and disk-maintenance queries include every session.

The management database writes a relation change and its descriptor revision together. Live index writers share the descriptor lock with this operation. Parent existence and cycle detection are checked in the same transaction as the update; folder placement and the first published descriptor are also atomic.

A group archive prepares each member in session-ID order, checks authority, writes and verifies a single ZIP, and rechecks the captured tree when committing the catalog entry and all member cleanup journals. Post-commit filesystem cleanup can resume after a crash. A plain session delete never cascades to children.
