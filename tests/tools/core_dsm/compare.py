#!/usr/bin/env python3
"""Print the sparse edge changes between reports made with the same tool version."""
import argparse
import csv
from pathlib import Path
import sys


def edges(report):
    with (report / 'edges.tsv').open(encoding='utf-8', newline='') as stream:
        return {(r['graph'], r['view'], r['consumer'], r['provider']): int(r['witnesses'])
                for r in csv.DictReader(stream, delimiter='\t')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path)
    parser.add_argument('after', type=Path)
    args = parser.parse_args()
    a, b = edges(args.before), edges(args.after)
    writer = csv.writer(sys.stdout, delimiter='\t', lineterminator='\n')
    writer.writerow(['graph', 'view', 'consumer', 'provider', 'change', 'before_witnesses', 'after_witnesses'])
    for key in sorted(a.keys() | b.keys()):
        before, after = a.get(key, 0), b.get(key, 0)
        if before != after:
            writer.writerow([*key, 'added' if not before else 'removed' if not after else 'reweighted', before, after])


if __name__ == '__main__':
    main()
