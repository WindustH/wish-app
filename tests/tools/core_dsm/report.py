#!/usr/bin/env python3
"""Write deterministic dependency evidence and sparse matrices from an offline Rust AST scan."""
import argparse
import csv
import json
import re
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

ROOTS = {'crate', 'self', 'super'}
IMPORTS = {'import', 'reexport'}
INDEX = {'module', 'inline-module', 'symbol', 'type-shadow', 'value-shadow'}


@dataclass(frozen=True)
class Record:
    file: str
    line: str
    column: str
    kind: str
    module: str
    path: str
    binding: str
    block: str

    @property
    def scope(self):
        return tuple(self.module.split('::')) if self.module else ()


def absolutize(path, scope):
    """Normalize literal roots only. Leading :: names an external crate in edition 2024."""
    if path.startswith('::'):
        return None
    parts = tuple(path.split('::'))
    if parts[0] == 'crate':
        return parts[1:]
    if parts[0] == 'self':
        return (*scope, *parts[1:])
    end = 0
    while end < len(parts) and parts[end] == 'super':
        end += 1
    return (*scope[:len(scope) - end], *parts[end:]) if end and end <= len(scope) else None


class Resolve:
    def __init__(self, records):
        self.modules = {r.scope: r.file for r in records if r.kind in {'module', 'inline-module'}}
        self.files = {r.file for r in records if r.kind == 'module'}
        self.symbols = {(*r.scope, r.path) for r in records if r.kind == 'symbol' and r.block == '0'}
        self.shadows = {(r.scope, r.kind, r.path) for r in records if r.kind.endswith('-shadow')}
        self.bindings = defaultdict(list)
        self.globs = defaultdict(list)
        self.block_bindings = set()
        for r in records:
            if r.kind not in IMPORTS:
                continue
            if r.block != '0':
                self.block_bindings.add((r.file, r.binding))
            elif r.binding == '*':
                self.globs[r.scope].append(r)
            elif r.binding != '_':
                self.bindings[r.scope, r.binding].append(r)

    def written(self, parts):
        for end in range(len(parts), -1, -1):
            if parts[:end] in self.modules:
                return self.modules[parts[:end]]
        raise AssertionError(parts)

    def binding_targets(self, r, tail, seen):
        return self.targets(r.path + ''.join('::' + x for x in tail), r.scope, seen | {r})

    def in_module(self, scope, parts, seen):
        if not parts:
            return {(scope, 'module')}
        head, *tail = parts
        child = (*scope, head)
        if child in self.modules:
            return self.in_module(child, tail, seen)
        if child in self.symbols:
            return {(child, 'associated-owner' if tail else 'symbol')}
        bound = self.bindings.get((scope, head), ())
        if bound:
            return set().union(*(self.binding_targets(r, tail, seen) for r in bound if r not in seen))
        result = set()
        for r in self.globs.get(scope, ()):
            # Query a glob only for the symbol actually named; don't expand all exports.
            if r not in seen:
                for module, kind in self.binding_targets(r, (), seen):
                    if kind == 'module':
                        result.update(self.in_module(module, parts, seen | {r}))
                    elif kind == 'external':
                        result.add(((*module, *parts), 'external-glob'))
        return result

    def targets(self, path, scope, seen=frozenset()):
        if path.endswith('::*'):
            path = path[:-3]
        normalized = absolutize(path, scope)
        if normalized is not None:
            return self.in_module((), normalized, seen)
        if path.startswith('::'):
            return {(tuple(path[2:].split('::')), 'external')}
        parts = tuple(path.split('::'))
        if parts[0] in ROOTS:
            return set()
        return self.in_module(scope, parts, seen) or {(parts, 'external-or-local')}

    def evidence(self, r):
        if r.kind == 'ownership':
            child = (*r.scope, r.path)
            return self.modules[child], self.modules[child], 'module', '::'.join(child)
        normalized = absolutize(r.path, r.scope)
        written = self.written(normalized) if normalized is not None else ''
        if r.kind not in IMPORTS and normalized is None and not r.path.startswith('::'):
            # Conservatively skip potential shadows anywhere in the module. We
            # don't know the precise lexical scope of a pattern or type parameter.
            head = r.path.split('::')[0]
            if r.block != '0' and ({(r.file, head), (r.file, '*')} & self.block_bindings):
                return written, '', 'block-import-not-resolved', ''
            if ((r.scope, 'type-shadow', head) in self.shadows
                    or ('::' not in r.path and (r.scope, 'value-shadow', head) in self.shadows)):
                return written, '', 'possible-shadow', ''
        targets = self.targets(r.path, r.scope, {r} if r.kind in IMPORTS else frozenset())
        if not targets:
            return written, '', 'unresolved', ''
        if len(targets) > 1:
            # Keep ambiguity visible; no guessed definition edge.
            return written, '', 'ambiguous', '|'.join(sorted('::'.join(path) for path, _ in targets))
        path, resolved = next(iter(targets))
        if resolved == 'module' and r.kind not in IMPORTS and normalized is None and '::' not in r.path:
            return written, '', 'bare-module-not-a-value-or-type', '::'.join(path)
        target = self.written(path) if resolved in {'module', 'symbol', 'associated-owner'} else ''
        return written, target, resolved, '::'.join(path)


def scc(nodes, edges):
    """Deterministic Kosaraju; the second pass visits the transposed graph."""
    succ = {n: set() for n in nodes}
    pred = {n: set() for n in nodes}
    for a, b in edges:
        succ[a].add(b)
        pred[b].add(a)
    seen, order = set(), []

    def descend(n):
        if n in seen:
            return
        seen.add(n)
        for m in sorted(succ[n]):
            descend(m)
        order.append(n)

    for n in sorted(nodes):
        descend(n)
    remaining = set(nodes)
    components = []
    for n in reversed(order):
        if n not in remaining:
            continue
        members, pending = [], [n]
        remaining.remove(n)
        while pending:
            m = pending.pop()
            members.append(m)
            for p in pred[m] & remaining:
                remaining.remove(p)
                pending.append(p)
        components.append(sorted(members))
    return sorted(components, key=lambda c: (-len(c), c))


def bucket(filename, depth):
    p = Path(filename)
    bits = (*p.parts[:-1], p.stem) if p.stem != 'mod' else p.parts[:-1]
    return '/'.join(bits[:depth])


def projections(files, graph):
    for name, prefix, depth in [('top', '', 1), ('files', '', None),
                                ('application-groups', 'application/', 2), ('application-files', 'application/', None),
                                ('http-files', 'server/http/', None),
                                ('http-handlers', 'server/http/', None),
                                ('storage-groups', 'storage/', 2), ('storage-files', 'storage/', None)]:
        scope = {f for f in files if f.startswith(prefix)}
        if prefix and name != 'http-handlers':
            scope |= {prefix.rstrip('/') + '.rs'} & files
        by = (lambda f: bucket(f, depth)) if depth else (lambda f: f)
        nodes = {by(f) for f in scope}
        edges = Counter()
        outside = Counter()
        for (a, b), count in graph.items():
            if a not in scope:
                continue
            if b not in scope:
                outside[bucket(b, 1)] += 1
            elif by(a) != by(b):
                edges[by(a), by(b)] += count
        yield name, nodes, edges, outside


def legacy(src, files, resolver):
    """Projection of the archived dsm_report.py regex, NOT the old broken HTTP view."""
    pattern = re.compile(r'\b(crate|super|self)((?:::\w+)+)\s*(?:::|\b)')
    pairs = Counter()
    for filename in sorted(files):
        text = re.sub(r'(?m)//.*$', '', (src / filename).read_text())
        scope = tuple(Path(filename).with_suffix('').parts)
        if scope[-1] in {'main', 'mod'}:
            scope = scope[:-1]
        for m in pattern.finditer(text):
            base, raw = m.groups()
            parts = tuple(raw.strip(':').split('::'))
            # Legacy pops only one scope for `super` and does not expand use groups.
            prefix = () if base == 'crate' else scope if base == 'self' else scope[:-1]
            target = resolver.written((*prefix, *parts))
            if target != filename:
                pairs[filename, target] += 1
    return pairs


def write_tsv(path, heading, rows):
    with path.open('w', encoding='utf-8', newline='') as f:
        writer = csv.writer(f, delimiter='\t', lineterminator='\n')
        writer.writerow(heading)
        writer.writerows(rows)


def report(records, src, out):
    out.mkdir(exist_ok=True, parents=True)
    resolver = Resolve(records)
    disk_files = {p.relative_to(src).as_posix() for p in src.rglob('*.rs')}
    unparsed = sorted(disk_files - resolver.files)
    graphs = {name: Counter() for name in ['written', 'definition', 'ownership', 'glob-sources']}
    evidence, unknown = [], []
    coverage = Counter()
    for r in records:
        if r.kind in INDEX:
            continue
        written, target, status, symbol = resolver.evidence(r)
        row = (r.file, r.line, r.column, r.module, r.kind, r.path, r.binding, written, target, status, symbol)
        coverage[r.kind, status] += 1
        if written or target:
            evidence.append(row)
        if status in {'unresolved', 'ambiguous', 'block-import-not-resolved', 'external-or-local', 'external-glob',
                      'possible-shadow', 'bare-module-not-a-value-or-type'} or r.kind in {'macro', 'unknown'}:
            unknown.append(row)
        if r.kind == 'ownership':
            if written != r.file:
                graphs['ownership'][r.file, written] += 1
        elif r.kind == 'macro':
            continue
        elif r.binding == '*':
            provider = written or target
            if provider and provider != r.file:
                graphs['glob-sources'][r.file, provider] += 1
        else:
            if written and written != r.file:
                graphs['written'][r.file, written] += 1
            if target and target != r.file:
                graphs['definition'][r.file, target] += 1
    graphs['legacy-regex-file-projection'] = legacy(src, resolver.files, resolver)
    heading = 'source line column module kind raw_path binding written_file definition_file status symbol'.split()
    write_tsv(out / 'evidence.tsv', heading, sorted(evidence))
    write_tsv(out / 'unresolved.tsv', heading, sorted(unknown))
    write_tsv(out / 'coverage.tsv', ['kind', 'status', 'witnesses'], [(*k, v) for k, v in sorted(coverage.items())])
    write_tsv(out / 'modules.tsv', ['module', 'file'], [('::'.join(m) or 'crate', f) for m, f in sorted(resolver.modules.items())])
    summary, node_rows, edge_rows = {}, [], []
    for mode, graph in graphs.items():
        summary[mode] = {}
        for view, nodes, edges, outside in projections(resolver.files, graph):
            components = scc(nodes, edges)
            summary[mode][view] = dict(nodes=len(nodes), edges=len(edges), largest_scc=max(map(len, components), default=0),
                                       nontrivial_sccs=[c for c in components if len(c) > 1],
                                       outgoing_pairs_by_target_top=dict(sorted(outside.items())))
            if mode == 'written':
                node_rows.extend((view, n) for n in sorted(nodes))
            edge_rows.extend((mode, view, a, b, count) for (a, b), count in sorted(edges.items()))
    write_tsv(out / 'nodes.tsv', ['view', 'node'], node_rows)
    write_tsv(out / 'edges.tsv', ['graph', 'view', 'consumer', 'provider', 'witnesses'], edge_rows)
    (out / 'summary.json').write_text(json.dumps(dict(graphs=summary, unparsed_files=unparsed), indent=2, sort_keys=True) + '\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scanner', required=True, type=Path, help='path to the locked, offline-built wish-dsm-extract')
    parser.add_argument('src', type=Path)
    parser.add_argument('out', type=Path)
    args = parser.parse_args()
    ast = subprocess.check_output([args.scanner.resolve(), args.src], encoding='utf-8')
    records = [Record(*r) for r in csv.reader(ast.splitlines(), delimiter='\t')]
    report(records, args.src, args.out)


if __name__ == '__main__':
    main()
