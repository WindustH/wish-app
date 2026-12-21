"""Every backend boundary guard is also included in normal discovery."""
from pathlib import Path
import tempfile
import unittest
from wish_test.architecture import check_architecture
from wish_test.paths import core_checkout

class ArchitectureTests(unittest.TestCase):
    def test_architecture_boundaries(self):
        self.assertEqual(check_architecture(core_checkout()), [])

    def test_executor_keeps_capabilities_but_not_wish_compaction_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            core = Path(directory)
            (core / "src/protocol").mkdir(parents=True)
            executor = core / "src/executor.rs"
            executor.write_text("use crate::protocol::upstream_compaction::UpstreamCompaction;")
            self.assertEqual(check_architecture(core), [])
            for source in ("pub mod compaction;", "use crate::{compaction::trim, session::Session};",
                           "if tokens > config.trigger_tokens { trim(); }"):
                with self.subTest(source=source):
                    executor.write_text(source)
                    self.assertTrue(check_architecture(core))

    def test_alias_projection_cannot_depend_on_the_application_session_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            core = Path(directory)
            (core / "src/protocol").mkdir(parents=True)
            (core / "src/application").mkdir()
            aliases = core / "src/application/env_aliases.rs"
            for source in (
                "use crate::{session::ToolOutcome, storage::resources};",
                "use crate::{application::{error}, session::{ToolOutcome}};",
                "use super::{other::{session}, error};",
            ):
                with self.subTest(source=source):
                    aliases.write_text(source)
                    self.assertEqual(check_architecture(core), [])
            for source in (
                "type Host = super :: session :: SessionSlot;",
                "use crate::application::session as runtime;",
                "use crate::{storage::resources, application::{error, session::{SessionSlot as Host}}};",
                "pub use super::{error, session::{self as runtime, SessionSlot}};",
            ):
                with self.subTest(source=source):
                    aliases.write_text(source)
                    self.assertEqual(check_architecture(core), [
                        "application/env_aliases.rs imports forbidden application session runtime"])

    def test_capability_settings_do_not_use_the_session_facade(self):
        with tempfile.TemporaryDirectory() as directory:
            core = Path(directory)
            (core / "src/protocol").mkdir(parents=True)
            (core / "src/application").mkdir()
            for name in ("config", "instructions"):
                path = core / f"src/application/{name}.rs"
                for source in (
                    "use crate::{application::capabilities::{ToolSwitches}, session::{SessionConfig}};",
                    "use super::capabilities::{ToolChanges, ToolDelivery};",
                ):
                    with self.subTest(path=path, source=source):
                        path.write_text(source)
                        self.assertEqual(check_architecture(core), [])
                for source in (
                    "use crate::application::{error, session::{ToolSwitches as Switches}};",
                    "type Changed = super :: session :: ToolChanges;",
                    "use super::{session as facade, capabilities};",
                ):
                    with self.subTest(path=path, source=source):
                        path.write_text(source)
                        self.assertEqual(check_architecture(core), [
                            f"application/{name}.rs must import capability settings from their definition, not the session facade"])
                path.unlink()

    def test_account_pool_does_not_depend_on_the_model_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            core = Path(directory)
            (core / "src/protocol").mkdir(parents=True)
            (core / "src/application").mkdir()
            pool = core / "src/application/account_pool.rs"
            for source in (
                "use crate::{protocol::error::AccountFailure, utils::time::Timestamp};",
                "use super::accounts::{AccountConfig, AccountRegistry};",
            ):
                with self.subTest(source=source):
                    pool.write_text(source)
                    self.assertEqual(check_architecture(core), [])
            for source in (
                "use crate::{application::{provider::Provider as Model}, protocol};",
                "use super::{provider as model, accounts};",
                "type Model = super :: provider :: Provider;",
            ):
                with self.subTest(source=source):
                    pool.write_text(source)
                    self.assertEqual(check_architecture(core), [
                        "application/account_pool.rs must not depend on the concrete model provider"])

    def test_resources_use_the_mime_definition_not_the_publisher(self):
        with tempfile.TemporaryDirectory() as directory:
            core = Path(directory)
            (core / "src/protocol").mkdir(parents=True)
            (core / "src/storage").mkdir()
            resources = core / "src/storage/resources.rs"
            resources.write_text("use crate::{utils::media_format::mime, storage::repository_error::RepositoryError};")
            self.assertEqual(check_architecture(core), [])
            for source in (
                "use crate::{utils, storage::{resources, media::mime as sniff}};",
                "use super::{media as artifact, repository_error};",
                "fn f() { super :: media :: mime(&[]); }",
            ):
                with self.subTest(source=source):
                    resources.write_text(source)
                    self.assertEqual(check_architecture(core), [
                        "storage/resources.rs must not take MIME detection from the artifact publisher"])
