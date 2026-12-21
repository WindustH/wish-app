//! The user's Library metadata, backed by `management.sqlite`.
//! Unknown/model-produced resources stay hidden. Atomic SQLite transactions preserve user choices
//! across repeated uploads, concurrent requests and process restarts.
use super::{RepositoryError, is_resource_id};
use crate::storage::management::{ManagementStore, resources::ResourceKind};
use serde::{Deserialize, Serialize};
use std::{collections::BTreeMap, path::Path};

pub mod bookmarks;
mod cleanup;
mod folders;
pub mod linked_folders;
pub use cleanup::{Cleanup, CleanupOptions, cleanup, cleanup_tracked, release_hidden};
pub use folders::{
  Folder, FolderInput, FolderMove, create_folder, delete_folder, move_items, rename_folder,
};

#[derive(Clone, Default, Deserialize, Serialize)]
pub struct Entry {
  pub visible: bool,
  pub pinned: bool,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub name: Option<String>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub display_name: Option<String>,
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Patch {
  pub visible: Option<bool>,
  pub pinned: Option<bool>,
  pub display_name: Option<String>,
}

/// Legacy `.library.json` shape (retained for validating & importing pre-v22 archive packages).
#[derive(Deserialize, Serialize)]
pub(crate) struct LegacyLibrary {
  pub version: u8,
  #[serde(default)]
  pub entries: BTreeMap<String, Entry>,
  #[serde(default)]
  pub folders: BTreeMap<String, Folder>,
  #[serde(default)]
  pub locations: BTreeMap<String, String>,
  #[serde(default)]
  pub bookmarks: BTreeMap<String, bookmarks::Bookmark>,
}

/// Read an item's presentation and virtual folder from SQLite.
pub fn item(
  management: &ManagementStore,
  owner: &str,
  id: &str,
) -> Result<(Entry, Option<String>), RepositoryError> {
  match management.get_resource(owner, id)? {
    Some(record) => Ok((record.entry(), record.folder_id)),
    None => Ok((Entry::default(), None)),
  }
}

/// A direct upload or link is an explicit add. Temporary crops never change an existing choice.
pub fn record_upload(
  management: &ManagementStore,
  owner: &str,
  id: &str,
  name: Option<String>,
  temporary: bool,
) -> Result<(), RepositoryError> {
  management.record_resource_library(owner, id, name, temporary, None, None)
}

pub fn check_parent(
  management: &ManagementStore,
  owner: &str,
  parent: Option<&str>,
) -> Result<(), RepositoryError> {
  management.check_library_folder_parent(owner, parent)
}

pub fn record_in_folder(
  management: &ManagementStore,
  owner: &str,
  id: &str,
  name: Option<String>,
  parent: Option<String>,
) -> Result<(), RepositoryError> {
  management.record_resource_library(owner, id, name, false, None, Some(parent))
}

pub fn record_link_preview(
  management: &ManagementStore,
  owner: &str,
  id: &str,
  name: Option<String>,
  display_name: Option<String>,
) -> Result<(), RepositoryError> {
  management.record_resource_library(owner, id, name, true, display_name, None)
}

pub fn record_input(
  management: &ManagementStore,
  owner: &str,
  additions: BTreeMap<String, Entry>,
) -> Result<(), RepositoryError> {
  management.record_input_resources(owner, additions)
}

pub fn update(
  management: &ManagementStore,
  owner: &str,
  id: &str,
  patch: Patch,
) -> Result<Entry, RepositoryError> {
  management.update_resource_library(owner, id, patch)
}

/// Delete only the owner's metadata row and (for `ResourceKind::File`) its stored disk bytes,
/// NEVER a linked source file.
pub fn delete(
  management: &ManagementStore,
  owner: &str,
  directory: &Path,
  id: &str,
) -> Result<(), RepositoryError> {
  if !is_resource_id(id) {
    return Err(RepositoryError::not_found());
  }
  let Some(record) = management.delete_resource_row(owner, id)? else {
    return Err(RepositoryError::not_found());
  };
  if record.kind == ResourceKind::File {
    match std::fs::remove_file(directory.join(id)) {
      Ok(()) => {}
      Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
      Err(error) => return Err(RepositoryError::internal(error)),
    }
  }
  Ok(())
}

pub(in crate::storage) type BatchOutcome<T> = (Vec<T>, Vec<(String, RepositoryError)>);

pub fn update_batch(
  management: &ManagementStore,
  owner: &str,
  ids: &[String],
  patch: Patch,
) -> Result<BatchOutcome<(String, Entry)>, RepositoryError> {
  management.update_resource_library_batch(owner, ids, patch)
}

pub fn delete_batch(
  management: &ManagementStore,
  owner: &str,
  directory: &Path,
  ids: &[String],
) -> Result<BatchOutcome<String>, RepositoryError> {
  let mut succeeded = Vec::new();
  let mut failed = Vec::new();
  for id in ids {
    match delete(management, owner, directory, id) {
      Ok(()) => succeeded.push(id.clone()),
      Err(error) => failed.push((id.clone(), error)),
    }
  }
  Ok((succeeded, failed))
}

pub fn display_name(value: &str) -> Result<String, RepositoryError> {
  let value = value.trim();
  if value.is_empty() || value.len() > 1024 || value.chars().any(char::is_control) {
    return Err(RepositoryError::invalid(
      "display name must be 1–1024 bytes without control characters",
    ));
  }
  Ok(value.to_owned())
}

pub(crate) fn validate_archive(value: &serde_json::Value) -> Result<(), RepositoryError> {
  let library: LegacyLibrary =
    serde_json::from_value(value.clone()).map_err(RepositoryError::internal)?;
  if library.version != 1 || library.folders.iter().any(|(id, folder)| id != &folder.id) {
    return Err(RepositoryError::invalid("invalid archive Library"));
  }
  validate_folder_graph(&library.folders)?;
  if library.locations.values().any(|id| !library.folders.contains_key(id)) {
    return Err(RepositoryError::invalid("invalid archive Library location"));
  }
  Ok(())
}

pub(crate) fn validate_folder_graph(
  folders: &BTreeMap<String, Folder>,
) -> Result<(), RepositoryError> {
  for folder in folders.values() {
    let mut next = folder.parent.as_deref();
    for _ in 0..=folders.len() {
      let Some(id) = next else {
        break;
      };
      if id == folder.id {
        return Err(RepositoryError::invalid("archive Library folder cycle"));
      }
      next = folders
        .get(id)
        .ok_or_else(|| RepositoryError::invalid("invalid archive Library folder"))?
        .parent
        .as_deref();
    }
    if next.is_some() {
      return Err(RepositoryError::invalid("archive Library folder cycle"));
    }
  }
  Ok(())
}
