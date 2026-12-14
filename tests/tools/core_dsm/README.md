# Core static dependency evidence

This is an offline diagnostic for a Rust source snapshot, not a build, call graph,
architecture gate, or promise of a cycle in executable behavior. Rows are
**consumers** and columns are **providers**. Run the same scanner and projections on
both revisions; do not compare a `written` graph to a `definition` graph.

```bash
# From the workspace; choose a private scratch directory, not the server data directory.
tool="$PWD/wish-app/tests/tools/core_dsm"
work="$(mktemp -d)"
cargo build --manifest-path "$tool/Cargo.toml" --target-dir "$work/target" --locked --offline
scanner="$work/target/debug/wish-dsm-extract"
pre=$(git -C wish-app rev-parse HEAD^)
post=$(git -C wish-app rev-parse HEAD)
for rev in "$pre" "$post"; do
  mkdir -p "$work/$rev"
  git -C wish-app archive "$rev" src | tar -x -C "$work/$rev"
  PYTHONHASHSEED=1 python3 -B "$tool/report.py" --scanner "$scanner" "$work/$rev/src" "$work/$rev/report"
  PYTHONHASHSEED=2 python3 -B "$tool/report.py" --scanner "$scanner" "$work/$rev/src" "$work/$rev/repeat"
  diff -qr "$work/$rev/report" "$work/$rev/repeat"
done
python3 -B "$tool/compare.py" "$work/$pre/report" "$work/$post/report" > "$work/delta.tsv"
(cd wish-app/tests && python3 -B -m unittest core_engine.test_dsm -v)
```

The scanner (`wish-dsm-extract 0.1.0`, locked `syn 2.0.118` and `proc-macro2 1.0.106`)
follows `mod` declarations from `src/main.rs`, not just file names. It reports
unvisited Rust files and rejects unsupported alternate `#[path]` module layouts
rather than silently resolving to the wrong file. Nested use groups are expanded
leaf by leaf; `self`, repeated `super`, and `crate` are interpreted from the
actual module including inline modules. An edition-2024 leading `::` is external.

- **`written`**: explicit `crate`/`self`/`super` paths, including each leaf of an
  import or re-export. The longest declared module prefix is the written provider;
  a path through a facade can count here even if its leaf is defined elsewhere
  or unresolved. Direct calls and type references use the same attribution.
- **`definition`**: best-effort static target, using declared symbols and
  module-level import/alias/re-export chains. It can recover an unqualified use
  through a glob by querying the specific name, never by adding all exports as
  edges. `associated-owner` attributes the path to the type/trait declaration,
  not to a method implementation. Don't treat this view as compiler resolution.
- **`ownership`**: `mod` declarations only. **`glob-sources`**: imports/re-exports
  of `*` only, not the set of all symbols they could supply. They are not added to
  either `written` or `definition`. Macro invocations/definitions are diagnostic
  only, without token expansion.
- **`legacy-regex-file-projection`**: approximate historical regex path extraction
  with the same new projection functions; not a replay of the legacy bucket/
  HTTP view implementation. It helps distinguish extraction from projection bugs.

`nodes.tsv` includes isolates; `edges.tsv` is a sparse matrix (one row per
unique directed pair per graph/view). Multiple witnesses increment the pair's
weight. The SCC algorithm is Kosaraju on distinct non-self pairs, regardless of
weights; largest SCC is one for a nonempty acyclic view. `evidence.tsv` supplies
source-file, one-based line/column, kind (`import`, `reexport`, `ownership`,
`type`, `call-or-value`, `unknown`, `macro`), written path, alias, written file,
definition file and resolution status. `modules.tsv` maps modules to files.
`coverage.tsv` counts collected syntax/status; `unresolved.tsv` records ambiguous,
unsupported, potentially shadowed, or otherwise unresolved references, including
ordinary local/external paths when the scanner can't tell them apart. `summary.json`
lists SCC members, graph sizes, unvisited files and outgoing file pairs from each
induced view grouped by target top layer. `compare.py` emits added/removed pairs and
weight changes, even when SCC membership is unchanged.

Files are the atomic node. Application/storage buckets group a parent file and
its submodules under the next path segment; top-level buckets use one segment.
`http-handlers` excludes `server/http.rs`; `http-files` includes it. Merging
nodes can manufacture closed walks: one bucket edge can end at a different file
from the start of the next edge. Inspect file witnesses before calling a bucket
SCC a code cycle.

**Limits:** Modules gated by exactly `#[cfg(test)]` are excluded from the production
graph. Other `cfg` branches are scanned together, not evaluated. Neither macros
(including derive/attributes) nor generated code are expanded. No method/trait
selection, type inference, dynamic or indirect dispatch, or full Rust namespace,
visibility and lexical-shadowing analysis. Block imports are read as evidence but
not followed at use sites; some possible pattern/generic shadows are conservatively
skipped. Ordinary module-relative definitions use a best-effort lookup; root-only
written counts and resolver counts answer different questions. Unknowns and
unvisited files are not evidence of an absent dependency. The regular architecture
check separately enforces selected directions, not a graph-wide DAG.
