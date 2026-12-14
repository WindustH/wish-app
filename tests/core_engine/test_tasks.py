"""Real-process black-box checks against Wish App's built-in shell tool."""

from wish_test.paths import ROOT
from pathlib import Path
import os
import shutil
import shlex
import subprocess
import tempfile
import unittest
from wish_test.embedded_core import prepare_fixture


@unittest.skipUnless(shutil.which("cargo") and os.name in ("posix", "nt"), "Cargo and desktop OS required")
class WishCoreShellTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="wish-core-shell-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        repo = ROOT
        prepare_fixture(repo / "fixtures/wish_core_shell/main.rs", cls.root,
                        "wish-core-shell-blackbox")
        # The race is ordered by the existing persistence mutex in the isolated
        # fixture; no sleeps in production and no test hooks in wish-core.
        runtime = cls.root / "src/task/runtime"
        runtime.mkdir(exist_ok=True)
        shutil.copyfile(repo / "fixtures/wish_core_shell/handoff.rs", runtime / "handoff.rs")
        with (cls.root / "src/task/runtime.rs").open("a") as output:
            output.write('\npub(crate) mod handoff;\n')
        with (cls.root / "src/task.rs").open("a") as output:
            output.write('\npub(crate) use runtime::handoff::run as review_handoff;\n')
        env = dict(os.environ)
        env["CARGO_TARGET_DIR"] = str(repo / ".cache/wish-core-agent-target")
        cls.target = os.environ.get("WISH_CORE_SHELL_TARGET")
        cls.runner = shlex.split(os.environ.get("WISH_CORE_SHELL_RUNNER", ""))
        build = ["cargo", "build", "--offline", "--manifest-path", str(cls.root / "Cargo.toml")]
        if cls.target:
            build += ["--target", cls.target]
        result = subprocess.run(build,
                                text=True, capture_output=True, timeout=180, env=env)
        if result.returncode:
            raise RuntimeError(result.stdout + result.stderr)
        cls.windows = os.name == "nt" or (cls.target and "windows" in cls.target)
        binary_dir = Path(env["CARGO_TARGET_DIR"])
        if cls.target:
            binary_dir /= cls.target
        cls.binary = binary_dir / "debug" / ("wish-core-shell-blackbox.exe" if cls.windows else "wish-core-shell-blackbox")
        cls.run_env = dict(os.environ)
        if cls.runner and "wine" in cls.runner[0]:
            cls.run_env["WINEPREFIX"] = str(cls.root / "wine")
            cls.run_env["WINEDEBUG"] = "-all"
            # This Rust console test needs neither .NET nor HTML; suppress Wine's component installers.
            cls.run_env["WINEDLLOVERRIDES"] = "winemenubuilder.exe,mscoree,mshtml="
            cls.addClassCleanup(lambda: subprocess.run(["wineserver", "-k"], env=cls.run_env, capture_output=True, timeout=5))

    def test_shell_operations(self):
        cases = ["windows"] if self.windows else ["basic", "tasks", "handoff", "edit", "background", "large_output", "interrupt", "shutdown", "executor"]
        for case in cases:
            with self.subTest(case=case):
                root = str(self.root / case)
                if self.windows and os.name != "nt":
                    root = "Z:" + root.replace("/", "\\")
                # Wine services may inherit stdio: a file avoids waiting for their pipe handles.
                with tempfile.TemporaryFile(mode="w+") as log:
                    try:
                        result = subprocess.run(self.runner + [str(self.binary), case, root],
                                                text=True, stdout=log, stderr=subprocess.STDOUT,
                                                timeout=60, env=self.run_env)
                    except subprocess.TimeoutExpired:
                        log.seek(0)
                        self.fail("shell case timed out: " + log.read())
                    log.seek(0)
                    self.assertEqual(result.returncode, 0, log.read())
