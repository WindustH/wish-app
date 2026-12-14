#!/usr/bin/env python3
"""Run current Wish tests against disposable local services; never live providers."""
import argparse
import os
import unittest
from wish_test.paths import ROOT

GROUPS = ("core_engine", "server_api", "extensions", "library_media")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("groups", nargs="*", help="all or " + ", ".join(GROUPS))
    parser.add_argument("--list", action="store_true", help="List test IDs without building or running")
    parser.add_argument("-k", help="Select IDs containing this substring")
    parser.add_argument("-q", "--quiet", action="store_true")
    args = parser.parse_args()
    groups = GROUPS if not args.groups or args.groups == ["all"] else args.groups
    if unknown := set(groups) - set(GROUPS):
        parser.error("Unknown groups: " + ", ".join(sorted(unknown)))
    os.environ.setdefault("CARGO_INCREMENTAL", "0")
    loader = unittest.TestLoader()
    if args.k:
        loader.testNamePatterns = [f"*{args.k}*"]
    suite = unittest.TestSuite(loader.discover(str(ROOT / group), top_level_dir=str(ROOT)) for group in groups)
    if loader.errors:
        parser.exit(1, "\n".join(loader.errors))
    if args.list:
        def ids(node):
            if isinstance(node, unittest.TestSuite):
                for child in node:
                    yield from ids(child)
            else:
                yield node.id()
        print("\n".join(ids(suite)))
        return 0
    if not suite.countTestCases():
        parser.error("No tests selected")
    result = unittest.TextTestRunner(verbosity=1 if args.quiet else 2).run(suite)
    return 0 if result.wasSuccessful() else 1

if __name__ == "__main__":
    raise SystemExit(main())
