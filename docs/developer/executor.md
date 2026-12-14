# Executor & Compaction

`wish-core::executor` owns the session state machine's model and tool actions. Wish App's `src/compaction/driver.rs` chooses what to do between them. The default Core driver does not run Wish policy, even for a loaded session with compaction settings.

```text
Idle ──(queued input / resume)──▶ Ready
                                    │
                            consume pending queue
                                    │
                                    ▼
                              CallingModel ──(tool calls)──▶ ExecutingTools
                                    │                              │
                                (final)                      settle batch
                                    └──────────────┬───────────────┘
                                                   ▼
                                            stable boundary ◀──▶ Compacting
                                                   │
                                      ┌────────────┴────────────┐
                                  more work                  no work
                                      ▼                         ▼
                                 CallingModel                 Idle

interrupt / failure / ToolOutcomeUnknown ──▶ Suspended
```

## Run loop, boundaries, and cancellation

`crate::compaction::run_with_boundary` has no model-turn ceiling. It runs until completion, interruption, or a genuine failure/unknown outcome. A stored turn-limit outcome from an older version can be resumed normally.

- **Boundaries**: At the start of each stable iteration, `RunBoundary::apply` runs pending updates. The server's `SelectionBoundary` applies mid-run provider/model switches here, executing encrypted-compaction handoffs before the next model turn.
- **Cancellation**: `run_scoped` creates a child `ExecutionControl` with `CancelOnDrop`. Outer cancellation wakes active model streams and propagates into running tools, so tool implementations must honor `&ExecutionControl` for clean shutdown.
- **Tool batches**: `ToolMode::Parallel` runs up to 8 tools concurrently (at most 64 calls per response) and commits outcomes in call order; `ToolMode::Serial` stops on the first `Unknown` outcome and cancels remaining calls. Any `Unknown` outcome suspends the run as `ToolOutcomeUnknown`.
- **Context overflow recovery**: When compaction is configured and a call fails with `ContextLengthExceeded`, Core records the failure. Wish requests a `ContextRejected` cutover, resuming only after generation replacement. A second rejection without intervening model progress is not retried.
- **Event ordering**: Streamed text/reasoning deltas notify observers immediately without hitting SQLite; all durable transitions, responses, and `Finished` events commit before notifying observers.

## Output-limit continuation

When a model stops with `MaxOutputLengthExceeded`, `executor/model/execute.rs` continues inside the same logical `ModelCallRecord`:

- Eligible completed text and reasoning are retained using the protocol's output-limit replay rules (discarding partial tool calls and bound signatures).
- A private in-memory `User` continuation prompt asks the model to continue without entering session history.
- Conversation continuation stops after **8 segments** or **262,144 reported output tokens**, whichever comes first. Usage totals sum across hops, remaining unknown if any hop did not report them, while `last_request_input_tokens` tracks only the last completed physical request.
- Each local summary uses the configurable mandatory continuation budget. On a truncated segment without a reported output count, they charge the requested cap (or the remaining budget when there is no supported cap or configured thinking can lift it). These charges never become reported usage. The segment limit also applies to wires that do not accept a token cap.

## Compaction (`src/compaction/`)

`Steps::collect` observes the queue without consuming it. Wish checks the last call before loading a full snapshot for cutover. `Steps::step` runs with no companion: no summary is planned, requested, or awaited beside a model/tool step or after the final answer.

`Session::snapshot` captures the active projection. Local trimming combines stored ranges over this snapshot or a `Session::project` selection of standby and tail entries. Provider validation and counting occur outside transactions. Core commits summary call records and their entries together; compatibility publication also preserves existing cursors, events and restart behavior. Wish supplies the history pointer text. No schema or HTTP contract change is required.

Compaction runs when `SessionConfig.compaction` is present (`0 < target_tokens < trigger_tokens`, `segment_tokens > 0`).

- **Triggers**: Automatic cutover checks `last_request_input_tokens` from the latest `Completed` `Conversation` call on the active generation matching the configured model. Overflow (`ContextRejected`) and manual calls (`POST /api/sessions/{id}/compact`) use the same cutover pipeline.
- **Sizing**: Candidate requests are measured via `ModelCaller::count_tokens` when supported, or via `TokenEstimator` (`4.0` bytes/token, `2048` tokens/image) calibrated by the actual-to-estimated ratio of the last qualifying conversation call.

### On-demand local summarization

1. Only inside `Compacting`, take the cutover snapshot and the latest completed conversation's observed input count. Skip fixed and opaque prefixes, promoted summaries and any already staged contiguous prefix. Split at complete replay units using `segment_tokens`; short tails are not forced into summaries. At most one remote count calibrates splitting. The final target check has its own probe budget.
2. Group adjacent full spans if necessary to cover them all in at most eight logical summaries. A rolling window of four requests shares the immutable snapshot and excerpt index. Each repeats the observed prefix, request-only instruction and tool schemas for prompt caching and identifies its own range. Tool selection is disabled; on wires without a suitable choice, historical calls and results become text in the side-call copy. No new tool call is executed or accepted as a summary.
3. As spans finish, free their slots but publish only contiguous, nonempty summaries in source order. On failure stop scheduling work; cancellation or failure never promotes an incomplete candidate. A later cutover can resume a committed prefix, including one created before upgrading. An intervening context edit may retain only a proved unchanged prefix.
4. Merge the staged summaries and raw tail, validate protocol replay, trim the oldest complete non-fixed units if still over `target_tokens`, and atomically promote the result. The public phase stays `Compacting` throughout, including while `standby_preparing` reports summary staging.

### Upstream compaction and handoffs

- **Upstream compaction**: When `ModelCaller::supports_upstream_compaction()` is true (OpenAI Responses `/compact` or Codex streamed `compaction_trigger`), cutover keeps the fixed prefix (`System` + `Developer { fixed: true }` or legacy records), inserts returned `UpstreamCompaction` items, and appends a non-fixed `Developer` notice quoting the latest user turn.
- **Provider-switch handoff**: Encrypted `UpstreamCompaction` items tag their originating `provider` in metadata. Switching to a provider that cannot read them runs one streamed `CompactionTranslation` call on the old provider (or inserts a `translated: false` placeholder if unavailable), storing a readable `handoff` in metadata so foreign wires receive a non-fixed `Developer` summary while the encrypted item stays intact for switching back.

## Ordered shutdown

On `SIGINT`/`SIGTERM` (or Windows close/shutdown):
1. `App::begin_shutdown` rejects new work and cancels all session `ExecutionControl`s.
2. HTTP stops serving and active runs/samplers drain.
3. `ShellTool::shutdown()` force-kills and reaps remaining shell subprocesses.
4. `Storage::shutdown()` drains pending writes, checkpoints WAL (`FULL`), and closes SQLite connections.
