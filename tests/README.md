# Wish App tests

Run from the App root with Python 3.11+, stable Rust and Node 22.19+:

```sh
python3 -B tests/run.py --list                       # inventory only
cargo build --locked                                 # prime the offline cache
cargo test --locked --bin wish                       # private Rust unit tests
cargo fetch --locked --manifest-path tests/tools/core_dsm/Cargo.toml
python3 -B tests/run.py core_engine
python3 -B tests/run.py server_api -k compaction
python3 -B tests/run.py extensions library_media
python3 -B tests/run.py                              # all four groups
python3 -B tests/tools/check_architecture.py
```

Full Linux coverage requires Chrome (`CHROME` overrides detection), Pillow,
ffmpeg, Poppler and OpenSSH. Shell-specific tests additionally use zsh, tmux
or Zellij when installed. Use a short temporary directory for Chrome's Unix
sockets. Tests create disposable configs, databases, ports and loopback model
providers. No personal credentials, paid provider or running Wish service required.

- `rust/` contains private unit tests. The existing `#[cfg(test)]` declarations
  resolve them only in Rust test builds, without exposing internals or adding a public library.
- `core_engine/` exercises the pinned runtime through App adapters, protocol vectors,
  storage, shell tasks and import boundaries. Core's own library tests stay in Core.
- `server_api/`, `extensions/`, `library_media/` exercise the CLI and HTTP API.
- `wish_test/` contains the test-only server harness, mocks and helpers. Web's
  optional integration runner reuses these; ordinary App tests need no Web checkout.
- `fixtures/` contains Rust probes and the canonical `error_contract/v1.json` wire
  samples. If the wire samples change, update Web's frozen copy in the same change.
- `tools/` contains the architecture checker, dependency scanner and opt-in probes.

Run an individual unittest with `cd tests && python3 -B -m unittest -v server_api.test_history`.
The runner compiles temporary Rust executables offline and caches them in
`tests/.cache`. Only white-box checks copy sources and instrument those copies.
By default `cargo metadata --locked` identifies the exact Core source used by App;
`WISH_CORE_REPO` overrides it for source probes. `WISH_APP_REPO` may select a
different App checkout. Never import tests in a production build, ship fixtures as
resources or add runtime switches solely for a test.

Some cases are opt-in: `WISH_PREVIOUS_APP_BIN` selects the pre-policy-split 0.3.1
binary; genuine historical archives, fault injection and MCP fixtures require the
specific binaries or isolated environment described in the respective modules.
`WISH_PDF_SAMPLE` enables a real-document check. Missing opt-in prerequisites are
reported as skips, not passes. Preserve wire compatibility, failure recovery and
permission checks when retiring redundant scenarios.
