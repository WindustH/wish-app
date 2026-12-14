#!/usr/bin/env python3
"""Run the same architecture rules as unittest discovery."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wish_test.architecture import check_architecture
from wish_test.paths import core_checkout

if __name__ == "__main__":
    errors = check_architecture(Path(sys.argv[1]) if len(sys.argv) > 1 else core_checkout())
    if errors:
        sys.exit("\n".join(errors))
    print("Architecture boundaries checked.")
