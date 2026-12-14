"""Application lifecycle regressions in a separate executable; no production test hooks."""

from wish_test.paths import APP, ROOT
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest
from wish_test.embedded_core import prepare_fixture


class WishCoreReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="wish-core-review-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        repo = ROOT
        fixtures = repo / "fixtures/wish_core_review"
        prepare_fixture(fixtures / "main.rs", cls.root, "wish-core-review-blackbox", full_mcp=True)
        app = cls.root / "src/application"
        shutil.copytree(APP / "src/application", app)
        shutil.copytree(APP / "resources", cls.root / "resources")
        shutil.copyfile(APP / "src/migration.rs", cls.root / "src/migration.rs")
        shutil.copytree(APP / "src/migration", cls.root / "src/migration")
        for source, target in [
            ("pool_validation", "account_pool"), ("credentials", "credentials"),
            ("drafts", "draft_uploads"), ("observations", "model_observation"),
        ]:
            with (app / (target + ".rs")).open("a") as output:
                output.write("\n" + (fixtures / (source + ".rs")).read_text())
        # Insert a one-shot barrier into copied blocking work only. No timing assumptions,
        # test endpoints, environment switches, or special files in the server.
        for name, marker in [
            ("session_edit/subtree", "SessionSlot::commit_removals(&slots, ||"),
            ("session_edit/deletion", "let commit = || Ok(db.begin_delete(&target.id, &target.journal)?);"),
            ("archives/writer", "self.original += bytes.len() as u64;"),
            ("attachments", "let slot_app = slot.app.clone();\n    let management = slot.management.clone();\n    slot.sender.with_media_dependencies"),
            ("library_cleanup", "let _publication = publication;"),
            ("storage_cleanup", "let _opening = opening;"),
        ]:
            path = app / (name + ".rs")
            source = path.read_text()
            assert source.count(marker) == 1, f"update the fixture checkpoint for {name}"
            hook = "crate::application::admission_fixture::checkpoint()?;"
            # ZIP pauses after a payload write; cleanup pauses with the publication lease held.
            replacement = (marker + "\n" + hook) if name == "archives/writer" else (hook + "\n" + marker)
            path.write_text(source.replace(marker, replacement))
        tree_delete = app / "session_edit/subtree.rs"
        source = tree_delete.read_text()
        marker = "for target in targets {"
        assert source.count(marker) == 1, "update the fixture post-commit crash point"
        tree_delete.write_text(source.replace(marker, "crate::application::admission_fixture::after_tree_commit();\n  " + marker))
        deletion = app / "session_edit/deletion.rs"
        source = deletion.read_text()
        marker = "let gate = drain(&slot, id, force).await?;"
        assert source.count(marker) == 1, "update the fixture writer-granted notification"
        deletion.write_text(source.replace(marker, marker + "\ncrate::application::admission_fixture::drained();"))
        terminal = cls.root / "src/task/runtime.rs"
        source = terminal.read_text()
        marker = "Ok::<_, TaskError>((terminal, (gate, admission)))"
        assert source.count(marker) == 1, "update the fixture PTY worker checkpoint"
        terminal.write_text(source.replace(marker,
            "crate::application::admission_fixture::checkpoint().map_err(std::io::Error::other)?;\n" + marker))
        shutil.copyfile(fixtures / "admission.rs", app / "admission_fixture.rs")
        shutil.copyfile(fixtures / "folders.rs", app / "folders_fixture.rs")
        shutil.copyfile(fixtures / "audit.rs", app / "audit_fixture.rs")
        with (cls.root / "src/storage/management.rs").open("a") as output:
            output.write("\n" + (fixtures / "relationships.rs").read_text())
        with (cls.root / "runtime/src/session.rs").open("a") as output:
            output.write("\n" + (fixtures / "replies.rs").read_text())
        with (app / "mod.rs").open("a") as output:
            output.write('''
mod audit_fixture;
mod folders_fixture;
pub(crate) mod admission_fixture;
pub(crate) async fn review_fixture(case: &str, root: std::path::PathBuf) {
  match case {
    "pool_validation" => account_pool::review_validation(root).await,
    "folders" => folders_fixture::run(root),
    "tree_handoff" | "tree_crash" | "tree_recover" => admission_fixture::tree(case, root).await,
    "deletion" => admission_fixture::deletion(root).await,
    "admission" => admission_fixture::run(root).await,
    "audit" => audit_fixture::run(root).await,
    "runtime" => audit_fixture::runtime(root).await,
    "credentials" => credentials::review_fixture(),
    "drafts" => draft_uploads::review_fixture(root).await,
    "observations" => model_observation::review_fixture().await,
    _ => panic!("unknown review case"),
  }
}
''')
        with (cls.root / "src/main.rs").open("a") as output:
            output.write("\npub(crate) mod application;\nmod migration;\n")
        cls.env = dict(os.environ, CARGO_INCREMENTAL="0", CARGO_TARGET_DIR=str(repo / ".cache/wish-core-agent-target"))
        result = subprocess.run(["cargo", "build", "--offline", "--manifest-path", str(cls.root / "Cargo.toml")],
                                env=cls.env, text=True, capture_output=True, timeout=600)
        if result.returncode:
            raise RuntimeError(result.stdout + result.stderr[-10000:])
        cls.binary = Path(cls.env["CARGO_TARGET_DIR"]) / "debug/wish-core-review-blackbox"

    def test_validate_request_with_all_accounts_cooling(self):
        with tempfile.TemporaryDirectory(prefix="wish-pool-validation-") as directory:
            result = subprocess.run([str(self.binary), "pool_validation", directory], env=self.env,
                                    text=True, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_tree_delete_commit_boundary_and_crash_replay(self):
        for cases in [(('tree_handoff', 0),), (('tree_crash', 73), ('tree_recover', 0))]:
            with tempfile.TemporaryDirectory(prefix="wish-tree-delete-") as directory:
                for case, code in cases:
                    with self.subTest(case=case):
                        result = subprocess.run([str(self.binary), case, directory], env=self.env,
                                                text=True, capture_output=True, timeout=15)
                        self.assertEqual(result.returncode, code, result.stdout + result.stderr)

    def test_hard_delete_admission_and_transactional_leaf_check(self):
        with tempfile.TemporaryDirectory(prefix="wish-delete-case-") as directory:
            result = subprocess.run([str(self.binary), "deletion", directory], env=self.env,
                                    text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_application_resource_guards(self):
        for case in ("credentials", "drafts", "observations", "audit", "runtime", "folders", "admission"):
            with self.subTest(case=case), tempfile.TemporaryDirectory(prefix="wish-core-review-case-") as directory:
                result = subprocess.run([str(self.binary), case, directory], env=self.env,
                                        text=True, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
