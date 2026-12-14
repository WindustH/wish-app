"""App source and the exact runtime checkout resolved by this App's Cargo.lock."""
from functools import cache
import json
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
APP = Path(os.environ.get("WISH_APP_REPO", ROOT.parent)).resolve()


@cache
def core_checkout() -> Path:
    # Only white-box scenarios need source. Listing tests and ordinary HTTP fixtures
    # must not run Cargo, need a sibling checkout, or silently use a different revision.
    if override := os.environ.get("WISH_CORE_REPO"):
        return Path(override).resolve()
    version = subprocess.check_output(["rustc", "-vV"], cwd=APP, text=True)
    host = next(line[6:] for line in version.splitlines() if line.startswith("host: "))
    metadata = subprocess.check_output(
        ["cargo", "metadata", "--format-version", "1", "--offline", "--locked", "--filter-platform", host],
        cwd=APP, text=True,
    )
    manifest, = (p["manifest_path"] for p in json.loads(metadata)["packages"] if p["name"] == "wish-core")
    return Path(manifest).parent
