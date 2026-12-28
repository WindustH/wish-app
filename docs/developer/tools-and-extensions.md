# Tools & Extensions

Wish separates built-in runtime capabilities (`src/tool/` + `src/task/`) from bundled supplier extension packages (`src/extensions/` + `src/extension_host/`).

## Capabilities and delivery modes

`src/capability.rs` defines the built-in `Capability` variants, and `src/application/capabilities.rs` maps per-session `ToolSwitches` and `ToolDelivery` (`tool` vs `command`):

- `perceive` (always enabled) and `shell` advertise directly as model function tools.
- Command-backed capabilities default to `"command"` for core tools (`library`, `history_search`, `task_delivery`, `web_fetch`, `web_search`, `ask_user`, `sessions`) and `"tool"` for `image_generate` (which defaults to disabled).
- On supported Linux hosts turning `shell` off advertises `script` instead. `application/script/worker.rs` runs Boa in a single-use child with resource limits, a syscall allowlist, no environment and no filesystem module loader. The broker (`host.rs`) validates requests, dispatches enabled commands without shell credentials, and commits the file overlay (`files.rs`) only after a normal worker exit. Direct tools stay direct; path-taking tools consume authorized snapshots. See `configuration` for grants and limits.
- `SessionTools` (`application/session/tools.rs`) enforces switches identically whether invoked directly by the model or via the shell bridge (`/api/sessions/{id}/commands/{name}`). Changing delivery uses `Session::defer_instruction_config` so active prompt prefixes stay intact until the next generation boundary. A deferred tool catalog is rebound on open and consumed once at activation; sealed generations retain their historical definitions.
- Structured outcomes (`ToolOutcome::Report`, `SuccessWithProjection`) keep rich JSON in `content.output` for UI inspectors while projecting concise `model_text` / `model_value` (with `$WISH_*` aliases) onto the model wire.

## Shell, tasks, and the CLI bridge

`ShellTool` (`src/tool/shell.rs`) and `TaskManager` (`src/task/`) supervise session commands using Unix process groups (`process-wrap`) or Windows Job Objects without allocating a PTY:

- Every shell invocation registers as a task (256 MiB capture cap, up to 16 active tasks per session, optional pre/post edit diffs for up to 16 regular files <= 2 MiB).
- Foreground commands can detach into the background via `wish task background <id|self>` or `background_tools_on_input`, reporting completion with an 8 KiB tail. Input-triggered detachment waits up to one second for an inline result; this timer starts when new input is observed and does not delay exit, cancellation, explicit detachment, or the command's hard timeout. `ShellTool` initializes lazily on first shell enable and stays alive if shell is turned off later so background work finishes cleanly.
- `SessionSlot::open` issues an ephemeral `bridge_token` (2 UUIDs) injected alongside `WISH_URL`, `WISH_SESSION`, `WISH_TASK_ID`, `WISH_TMPDIR`, `$WISH_*` aliases, and `<data_dir>/bin` on `PATH`. Bridge routes validate that token directly rather than going through global `/api` auth.

## Extension packages (`src/extensions/` & `src/extension_host/`)

Search, webpage fetch, image and audio suppliers live as self-contained packages under `src/extensions/<supplier>/` registered once in `src/extensions/registry.rs`. `contract.rs` defines the package, registration, permission and fixed read bindings without importing suppliers. `catalog.rs` provides lookups. Each package owns its `presets.json`, typed request validation, and `Executable` implementation, returning an erased `Invocation` so the host can invoke them without branching on the vendor.

Suppliers own their paths, query parameters, payloads, and response decoding. Drivers with identical authentication use `extensions/shared/auth.rs` to turn a `Draft` into a `Call`: plain Bearer for API keys. Provider-specific authentication and required headers stay with the supplier; the shared helper does not send requests.

The Sound integration uses the fixed hosted MCP transport described by [Codex](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/codex-mcp/src/mcp/mod.rs), not a public REST generation API. It validates `connector_openai_audiogen` before calling an allowlisted tool. Do not log the MCP response. Signed download URLs stay in memory, and only bounded HTTPS Sediment downloads with the expected byte count are accepted. Test offline using `cargo build --features mcp-read-test-fixtures` and `WISH_MCP_READ_TEST_BIN=target/debug/wish PYTHONPATH=tests python3 -m unittest extensions.test_sound`. Never deploy a fixture binary.

Shared host runtimes enforce two key safety invariants:
- **Paid image safety**: The image runner chooses an account before submitting a paid request and never automatically retries or fails over after an uncertain submission outcome. Artifact downloads are bounded and omit account credentials.
- **Immutable fetch snapshots (`storage/snapshots.rs`)**: Continuation paging cursors bind to immutable snapshots paired with the originating extension and service ID.

`wish web_search`, `wish web_fetch`, `wish audio_generate` and `wish image_generate` each provide `list [TAG ...]`, `inspect TOOL` and `call TOOL --json '<arguments>'` (or `--stdin`). Lists are scoped to the command and return enabled tools with eligible service IDs in settings order. Inspection includes models, capabilities and schemas. Only registered tools in the command's category can be inspected or called. Pass `service` in a tool's arguments, or use `--service ID` on a simple request to override the first compatible service. An explicit choice never silently switches to another service.

For direct delivery, `extension_tools` can also execute a discovered tool on model APIs that restrict function names to the advertised list: `{"action":"call","tool":"openai_image","arguments_json":"{\"prompt\":\"Lake\",\"service\":\"studio\"}"}`. Only registered, directly enabled extensions are accepted. This delegates to the same named tool handler, not a second invocation. Discovery does not contact suppliers.

## MCP, skills, peers, and folders

- **MCP (`src/mcp.rs`, `src/application/mcp.rs`)**: Wraps `rmcp` over `ReqwestTransport` and `process-wrap`. `McpHub` manages lazy per-session or shared instances, shares per-server tool catalogs, reaps idle instances every 5 seconds, forwards `notifications/cancelled` on client disconnects, and saves binary outputs under `data_dir/shell/<session_id>/mcp/`.
- **Skills (`src/application/skills.rs`)**: Scans `.agents/skills` in `cwd`, `<config_dir>/skills`, and `skills.dirs` on demand inside `blocking`, ranking matches across names, categories, descriptions, and CJK bigrams.
- **File mentions (`application/library_tool.rs`)**: The `library` model tool and authenticated `wish library` bridge share the `mention` request. An optional JSON integer `line` in `1..=9007199254740991` is mutually exclusive with `page` and `time`; its output includes `mention.line` and `wish://resource/OWNER/ID#line=N` Markdown. Coordinates belong to the result/history, not the underlying resource descriptor. Registration of a local path uses the existing hidden-link path without counting lines. PDF/time output retains the original query format.
- **Peers (`application/peer_commands.rs`)**: Powers `wish session` with ownership checks (`created_by`), alias translation and resource sharing under `resource_publication`, and direct enqueueing (`source: session_message`) into the target session.
- **Folders (`storage/management/folders.rs`)**: Lives exclusively in `management.sqlite` (`folders` table and `sessions.{folder,pinned}` columns) so folder listings and tree moves only touch single index pointers.

## Session browsers

The optional `browser` capability owns a headless Chromium process and a private
temporary profile per live session. Set `browser_executable` to an absolute path
on the **server**, or leave it empty for executable discovery. Set
`defaults.tools.browser` for new sessions or change the individual session's
built-in tool settings. The default is off. Disabling the capability, unloading
the session or stopping the server releases the browser and its temporary profile.

With shell access, server Chromium can reach loopback and LAN services on the
development host. SSH alone does not authenticate local HTTP requests; configure
`bearer_token_env` to require a credential for the API as well.

Without shell access, server Chromium uses a per-profile TCP gateway. It resolves
and checks the destination before connecting, including subresources and redirects.
Loopback, private and link-local addresses are not available. Direct connections,
HTTP CONNECT and unauthenticated SOCKS5 hops use the checked IP, not a second
DNS lookup. Restricted mode does not support a manual HTTPS proxy. Changing the
shell grant closes the old server browser. Device browsers and linked HTML preview
origins are separate features; a linked HTML site can load non-hidden assets from
its directory tree. Keep unrelated private files outside a site's directory.

The model function and `wish browser --output-json --stdin` use the same page
and action dispatcher. `observe` returns document-specific element references.
`evaluate` accepts a JavaScript function and a JSON argument. It runs in the
page and awaits the result. A shell script can orchestrate multiple browser
commands across navigations. Screenshots and JSON results larger than 24 KiB
are saved as session files. Run `wish browser --schema` for action arguments.

Browser calls can select the server or client with the `target` field.
`{"action":"targets"}` lists the two targets without launching Chromium.
A client attachment uses a single-use ticket scoped to the session and to the
client role. Each session accepts one attached device. Requests and replies
carry a sequence number. Disabling the capability or closing the attachment
ends the connection. An interrupted action has an uncertain outcome.
Existing calls with no target use the server while no device is attached.
When a device is attached, callers must specify the target.

The Tauri sidebar renders its device page locally. The attachment carries agent commands and results. Server Chromium runs independently and creates a screenshot only for an explicit screenshot action.
