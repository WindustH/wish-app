"""Exercise the runtime as a Cargo dependency and build the application adapters under test."""

import json
import re
from .paths import APP, core_checkout
from pathlib import Path
import shutil


ENGINE_MODULES = ("capability", "extensions", "extension_host", "client", "protocol", "storage", "tool", "task", "utils", "transport")


def prepare_fixture(fixture: Path, root: Path, package: str, *, full_mcp: bool = False) -> None:
    whitebox = full_mcp or fixture.parent.name == "wish_core_agent"
    if whitebox:
        # These two suites add private session probes or primitive StoredValue impls.
        # Keep them in an isolated copy of the library, never in the app or production tree.
        core = core_checkout()
        runtime = root / "runtime"
        shutil.copytree(core / "src", runtime / "src")
        shutil.copyfile(core / "Cargo.toml", runtime / "Cargo.toml")
        shutil.copytree(core / "protocol", runtime / "protocol", ignore=shutil.ignore_patterns("target"))
    cargo = (APP / "Cargo.toml").read_text()
    dependencies = cargo[cargo.index("[dependencies]"):]
    # The white-box suites deliberately exercise a local, instrumentable source copy.
    # All other suites link the exact production Git revision from the App lockfile.
    if whitebox:
        dependencies, count = re.subn(r"^wish-core = .*", lambda _: 'wish-core = { path = ' + json.dumps(str(runtime)) + ' }', dependencies, flags=re.M)
        assert count == 1, "expected one Wish runtime dependency"
    (root / "Cargo.toml").write_text(
        f'[package]\nname = "{package}"\nversion = "0.0.0"\nedition = "2024"\n\n{dependencies}'
    )
    # Reuse the production resolution (including locked versions no longer
    # selectable in a fresh offline resolution); Cargo updates the root entry.
    shutil.copyfile(APP / "Cargo.lock", root / "Cargo.lock")
    src = root / "src"
    src.mkdir(exist_ok=True)
    if fixture.parent.name == "wish_core_agent":
        with (runtime / "src/lib.rs").open("a") as out:
            out.write((fixture.parent / "storage_values.rs").read_text())
    shutil.copyfile(fixture, src / "fixture.rs")
    with_driver = fixture.parent.name in {"wish_core_agent", "wish_core_budget"}
    modules_to_copy = ENGINE_MODULES + (("compaction",) if with_driver or full_mcp else ())
    for name in modules_to_copy:
        if (APP / "src" / (name + ".rs")).is_file():
            shutil.copyfile(APP / "src" / (name + ".rs"), src / (name + ".rs"))
        if (APP / "src" / name).is_dir():
            shutil.copytree(APP / "src" / name, src / name)
    modules = "\n".join(f"pub mod {name};" for name in modules_to_copy)
    with (src / "storage.rs").open("a") as out:
        out.write("\npub use wish_core::storage::{ListId, Transaction};\n")
    policy = APP / "src/application/history_queries/reply_links.rs"
    if fixture.parent.name == "wish_core_history":
        shutil.copyfile(policy, src / "reply_links.rs")
        modules += "\nmod reply_links;"
    if full_mcp:
        shutil.copyfile(policy, runtime / "src/reply_links.rs")
        with (runtime / "src/lib.rs").open("a") as out:
            out.write("\nmod reply_links;\n")
        shutil.copyfile(APP / "src/mcp.rs", src / "mcp.rs")
        shutil.copytree(APP / "src/mcp", src / "mcp")
        modules += "\npub(crate) mod mcp;"
    elif (APP / "src/mcp/read.rs").is_file():
        # The bundled Coding Plan extension references the standalone read transport;
        # lower-layer harnesses do not need the application-coupled generic MCP registry.
        (src / "mcp").mkdir()
        shutil.copyfile(APP / "src/mcp/read.rs", src / "mcp/read.rs")
        (src / "mcp.rs").write_text("pub(crate) mod read;\n")
        modules += "\npub(crate) mod mcp;"
    if with_driver:
        shutil.copyfile(fixture.parent.parent / "wish_driver.rs", src / "executor.rs")
        modules += "\npub mod executor;"
    else:
        modules += "\npub use wish_core::executor;"
    (src / "main.rs").write_text(
        "pub use wish_core::session;\n"
        f"{modules}\n"
        "pub use protocol::error::Error;\n"
        "mod fixture { use crate as wish_core; include!(\"fixture.rs\"); pub fn run() { main(); } }\n"
        "fn main() { fixture::run(); }\n"
    )
