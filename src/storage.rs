//! Wish product stores alongside the runtime database.
pub use wish_core::storage::{
  DatabaseShape, ReadList, RunProjection, Storage, StorageError, StorageOptions, StoredValue,
  archive, database_shape,
};
pub mod calendar;
pub mod chat_run_projection;
pub mod data_dir;
pub mod files;
pub mod management;
pub mod mcp_files;
pub mod measurement;
pub mod repository_error;
mod resource_schema;
pub mod resources;
pub mod snapshots;
pub mod task_records;
