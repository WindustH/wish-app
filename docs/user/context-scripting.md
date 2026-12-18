# Context scripting

**Context scripting** is an opt-in model tool, `context`, independent of Shell. Enable
it in tool settings for one session, or set `defaults.tools.context` to `true` for
new sessions. An operator can also send `{"context":true}` to the session's `PUT
/api/sessions/{id}/tools` endpoint while idle. The tool is available on Linux x86-64
and arm64, with the same worker requirements as `script`.

Call `context` directly, not through the CLI or `wish.call`. For example,
`{"code":"return context.capabilities().budget"}` reads the model's context budget.
The tool accepts an async JavaScript function body in `code`. Every invocation has
its own isolated worker with `context`, `state`, `assert` and `console.log`, but **no**
`fs`, `wish`, shell, Node, network, module loader or environment access. Only returned
JSON and logs are reported as the tool result. The program itself and the result
are part of normal history. Do not use `state` as a secret store.

## Save a reference and measure a change

```js
// First context call
const c = context.snapshot();
state.beforeResearch = c;
state.phase = { name: 'research', done: false };
return c.units().map(u => ({ id: u.id, tokens: u.tokens, locked: u.locked }));
```

```js
// A later call, possibly after a restart or a context replacement
const c = context.snapshot();
return state.beforeResearch.diff(c);
```

`state` is private to the session. Save JSON values, whole snapshots or selections
of stored entries, including nested references. A reference records IDs and directory
metadata, not another copy of the message text. The `$wishView` key is reserved.
Save draft note text as a string, not a view containing a temporary note or a new
opaque compaction result. `delete state.beforeResearch` forgets an anchor. Disabling
the tool removes access but does not erase state. State is not copied to forks or
exported in archives. Deleting or archiving the live session clears its state.

A successful worker publishes all state changes with a version check. Errors, timeouts
and version conflicts discard staged writes and edits. A saved variable is **not** proof
that an edit was applied: `commit()` stages a separate change for the next stable
execution boundary. Inspect `context.capabilities().lastEdit` in a later call for
the last edit result since this session was opened. The server also records a
`context_edit` event. A pending edit does not survive a process restart.

## Find and edit a complete unit

```js
const c = context.snapshot();
const candidates = c.units().filter(u => !u.locked && u.tokens > 5000);
return candidates.map(u => ({ id: u.id, tokens: u.tokens,
  entries: u.entries.map(e => [e.id, e.role, e.tool, e.preview]) }));
```

```js
// Use a real, reviewed ID from the directory, not an array offset.
const c = context.snapshot();
const target = c.findUnique(e => e.id === 176);
assert(!target.locked);
const next = c.without(target);
return { diff: next.preview(), validation: next.validate() };
```

```js
// Replace one reviewed unit with an assistant-authored working note.
const c = context.snapshot();
const unit = c.units().find(u => u.id === 176);
assert(unit && !unit.locked);
const i = c.entries.indexOf(unit.entries[0]);
const next = c.slice(0, i).note('Schema reviewed; migration remains to be tested.')
  .concat(c.slice(i + unit.entries.length));
return next.commit();
```

- `snapshot()` returns the settled active prefix. It excludes the unfinished tool
  turn, queued input and request-only instructions. Nothing is prepended to ordinary
  model messages. An entry exposes `id`, `unitId`, `role` (`type`), `tokens`, `fixed`,
  `locked` and, where relevant, `tool` and `callId`. `text`, `preview` and `arguments`
  are lazy. Instructions, reasoning and encrypted data are not readable. Media appear
  as placeholders. Reading inactive anchored text also requires History permission.
- Views are immutable. `slice(start,end)` uses zero-based entry offsets and an exclusive
  end. `extend(start,end)` appends a range of the current snapshot. `filter(fn)` selects
  entries; `find(fn)` and `findUnique(fn)` return entries. `without(unitIdOrEntry)`
  removes an entire replay unit, which may include a user message alongside its reply.
  `note(text)` appends an assistant note **at the end of the chosen slice**.
- A publishable view keeps instructions, the latest user request, and the last unit in
  place. Keep the original order, the fixed prefix first and the current turn last.
  Never split a tool batch. `validate()` checks replay and provider formatting without committing.
- `commit()` does not rewrite history. The host rechecks against the settled session,
  retains the entire new suffix including tool results, validates the request again,
  and atomically switches generation. A no-op does not switch. Only one nontrivial
  plan per tool batch can be staged. A stale plan is rejected rather than blindly
  rebased. The normal compaction policy remains available.
- Local summaries are generated only at compaction, using the edited context. Edits
  never start summary work. If an earlier cutover left completed summaries on standby,
  only contiguous, verified spans of the unchanged prefix can be reused. This does not
  preserve a provider's incremental continuation across a generation switch.

## Restore a unit from a previous generation

With History enabled, `context.generation(n)` opens a sealed generation in **this
session**. Use generation numbers from history, not message sequence numbers. The
current generation returns `snapshot()`; standby, missing or pruned data are not
available. Clearing the working context does not erase history. Historical text is
past data, not a new task. Opening a generation does not send its contents to the
model or call a provider.

```js
// Example IDs only. Choose a complete inactive unit and review the splice.
const c = context.snapshot();
const old = context.generation(96);
const unit = old.filter(e => e.unitId === 29254);
assert(unit.length && !unit.entries.some(e => c.find(a => a.id === e.id)));
const i = context.capabilities().fixedPrefixLength;
const next = c.slice(0, i).concat(unit).concat(c.slice(i));
return { diff: next.preview(), validation: next.validate() };
// To apply, rebuild the view and return next.commit() instead.
```

Insert between complete units before the latest request. A unit can include the
user message, reasoning, calls and results. Its order must remain intact. Historical
instructions and transient events cannot be restored. `state` can save selections
for reuse; older anchors without generation metadata need their source opened
explicitly. The worker handles references. Publication stores restored messages
as context-only entries with fresh IDs, not new conversation history or tool executions.

`role === 'compaction'` means encrypted history, not an empty message. Restore it
only with its original provider. Avoid overlapping summaries: the host cannot
inspect the encrypted content. Active encrypted units are locked. `filter()` and
`without()` cannot discard them at commit. Only after reviewing the loss, use
`c.dropCompaction(entryId)` to explicitly remove a completed encrypted unit; that
permission does not persist in state. Provider compaction can replace a prefix
containing encrypted history only with its complete returned replacement.

## Context budget reminders

When `context` is available, Wish appends a brief reminder to the next conversation
request at 85% and 95% of the earlier of the automatic compaction trigger and the model
window. A jump into the higher band sends just one reminder. These are request-only
notices, not new user messages, edits, or instructions to compact automatically. Each
band is announced at most once for the current generation, model and limits in an open
session. Compaction and context edits start a new generation.

`context.capabilities().budget` reports `windowTokens` (configured model window or
catalog value), `triggerTokens` and `lastInputTokens`. Unknown or disabled fields
are `null`. Input is the last completed physical request in the active generation for
this model, not a sum across calls or a count of the next prompt. Without reported
usage, the reminder labels a local estimate. Without either limit, there is no reminder.
This feature never calls a provider count endpoint or changes compaction thresholds.

## Measurement and provider calls

`estimate()` is a local estimate for entries only. `a.diff(b)` reports entry counts
and estimates for `before`, `after`, `commonPrefix`, `commonSuffix`, `removed` and
`added`, comparing stored identities, not matching strings. `b.preview()` or
`context.analyze(b)` compares against the active snapshot. `remainingTokens` counts
everything after the common prefix, **including** a matching suffix. A different
generation resets incremental continuation. These are not cache-hit or billing
predictions: tool schemas, provider formatting, routing, cache lifetime and request-only
instructions can also change. `validate().estimatedRequestTokens` includes the request
settings and tools. `capabilities().previousUsage` reports recent completed conversation
usage if available; an absent counter is unknown, not zero.

```js
const c = context.snapshot();
const caps = context.capabilities();
if (!caps.upstreamCompaction) return c.estimate();
const smaller = await c.compact();
return { usage: smaller.usage, diff: smaller.preview(), validation: smaller.validate() };
```

`context.capabilities()` reports generation, fixed prefix length, configured incremental
mode availability, and `upstreamTokenCount` / `upstreamCompaction`. Where supported,
`await view.countTokens()` asks the configured provider for an input count. `await
view.compact()` accepts only an unchanged active prefix, stopping before the protected
tail. It keeps fixed instructions and returns a new view with opaque provider items.
Use `smaller.commit()` **in the same invocation** to stage the replacement if desired.
Neither provider operation publishes an edit. Both may incur charges even if the
script fails or the result is discarded. There is no implicit paid fallback.

Limits per invocation: default 10 seconds (`timeout` in seconds, max 60), one count
and one compaction, 16 validation/measurement operations, 64 inline items (notes up to
16 KiB each), 64 KiB result and logs, 1,024 bridge frames, 5 MiB per frame, 48 MiB
transfer. Session limits: 256 KiB JSON state, 32,000 references and 2 MiB including
the saved directory. Snapshots support up to 32,000 entries within the bridge limits. Up to eight sealed
generations (32,000 historical entries total) can be opened per invocation.
