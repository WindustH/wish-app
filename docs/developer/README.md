# Developer Notes

`wish-app` builds the single Rust 2024 executable (`wish`). Cargo fetches
[Wish Core](https://github.com/WindustH/wish-core) at the exact Git revision in
`Cargo.toml`; `cargo build --locked` works from this repository alone.
To upgrade Core, change `rev`, run `cargo update -p wish-core`, and commit both
manifest and lockfile. For unpublished work use a local Cargo `[patch]` override,
not a committed path dependency. The runtime builds independently.

These notes cover how the engine is layered, how sessions and tools execute, and which invariants must hold when changing serialized types or schemas.

For installation, `config.json`, or HTTP API usage, see the [User Guides](../user/README.md).

## Building and checking

Standard Cargo commands build and lint the crate:

```sh
cargo fmt --check
cargo clippy --all-targets
cargo build --release
```

App tests, mocks, temporary-crate fixtures and import checks live in the isolated
[`tests/`](../../tests/README.md) module, not in `src/`. The runtime source for
white-box checks is located from the locked Cargo graph.

```sh
cargo test --locked --bin wish
python3 -B tests/run.py --list
python3 -B tests/run.py server_api -k compaction
python3 -B tests/tools/check_architecture.py
```

Serialized types under Core’s `src/session/` and `protocol/src/protocol/` are part of the on-disk database format. Any breaking change to stored fields, enum variants, or SQLite schemas requires a matching step under `src/migration/`.

## Architecture index

- [System Architecture](architecture.md) — Startup sequence, module layering, HTTP delegation boundaries, and blocking-work admission.
- [Client & Transport](client.md) — `Client<T>`, subscription token renewal, retry lanes, timeouts, and Gemini stream recovery.
- [Protocol Layer](protocol.md) — `ModelUseProtocol` dialects, interrupted stream replay rules, `Endpoint`, `Error`, and auxiliary protocols.
- [Session Engine](session.md) — Single-owner `Session` model, durable queue, context generations, crash settlement, history search, and call records.
- [Executor & Compaction](executor.md) — Run loop, selection boundaries, cancellation scopes, output continuation, and local/upstream compaction.
- [Storage & Migrations](storage-and-migration.md) — Single-writer SQLite engine, `StoredValue::KIND`, resources/aliases, and startup format migrations.
- [Tools & Extensions](tools-and-extensions.md) — Capability delivery, shell/task supervision, supplier extension isolation, MCP, skills, peers, and folders.
