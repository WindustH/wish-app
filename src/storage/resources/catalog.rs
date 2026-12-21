//! Paged resource descriptions backed by `management.sqlite`; file contents are never returned.
use crate::storage::{
  management::{ManagementStore, resources::ResourceKind},
  repository_error::RepositoryError,
};
use serde::Serialize;
use std::path::Path;

#[derive(Serialize)]
pub struct Item {
  pub id: String,
  pub mime_type: String,
  pub byte_count: u64,
  pub modified_at: u64,
  pub linked: bool,
  pub available: bool,
  pub name: Option<String>,
  pub display_name: Option<String>,
  pub local_path: Option<String>,
  #[serde(skip_serializing_if = "Option::is_none")]
  pub url: Option<String>,
  pub visible: bool,
  pub pinned: bool,
  pub folder: Option<String>,
}

#[derive(Serialize)]
pub struct Page {
  pub items: Vec<Item>,
  pub next: Option<usize>,
  pub total: usize,
  pub folders: Vec<super::library::Folder>,
}

pub fn contains(
  management: &ManagementStore,
  owner: &str,
  id: &str,
) -> Result<bool, RepositoryError> {
  management.resource_exists(owner, id)
}

pub fn list(
  management: &ManagementStore,
  owner: &str,
  directory: &Path,
  start: usize,
  limit: usize,
  include_hidden: bool,
) -> Result<Page, RepositoryError> {
  list_in(management, owner, directory, start, limit, include_hidden, None)
}

pub fn get(
  management: &ManagementStore,
  owner: &str,
  directory: &Path,
  id: &str,
) -> Result<Option<Item>, RepositoryError> {
  Ok(management.get_resource(owner, id)?.map(|row| item_from_row(directory, row)))
}

fn item_from_row(
  directory: &Path,
  row: crate::storage::management::resources::ResourceRecord,
) -> Item {
  let (linked, available, byte_count, name, local_path) = match row.kind {
    ResourceKind::Website => (false, true, 0, row.name, None),
    ResourceKind::Link => {
      let path_str = row.source_path.clone().unwrap_or_default();
      let path = Path::new(&path_str);
      let name = row.name.or_else(|| path.file_name().map(|n| n.to_string_lossy().into_owned()));
      match std::fs::metadata(path) {
        Ok(meta) if meta.is_file() => (true, true, meta.len(), name, Some(path_str)),
        _ => (true, false, row.byte_count, name, Some(path_str)),
      }
    }
    ResourceKind::File => {
      let path = directory.join(&row.resource_id);
      match std::fs::metadata(&path) {
        Ok(meta) if meta.is_file() => (false, true, meta.len(), row.name, None),
        _ => (false, false, row.byte_count, row.name, None),
      }
    }
  };
  Item {
    id: row.resource_id,
    mime_type: row.mime_type,
    byte_count,
    modified_at: row.modified_at,
    linked,
    available,
    name,
    display_name: row.display_name,
    local_path,
    url: row.url,
    visible: row.visible,
    pinned: row.pinned,
    folder: row.folder_id,
  }
}

pub fn list_in(
  management: &ManagementStore,
  owner: &str,
  directory: &Path,
  start: usize,
  limit: usize,
  include_hidden: bool,
  folder: Option<&str>,
) -> Result<Page, RepositoryError> {
  let folders = management.list_library_folders(owner)?;
  if let Some(folder) = folder
    && folder != "/"
    && !folders.iter().any(|item| item.id == folder)
  {
    return Err(RepositoryError::not_found());
  }
  let rows = management.list_owner_resources(owner)?;
  let filtered: Vec<_> = rows
    .into_iter()
    .filter(|row| {
      (include_hidden || row.visible)
        && folder.is_none_or(|f| row.folder_id.as_deref().unwrap_or("/") == f)
    })
    .collect();
  let total = filtered.len();
  let items =
    filtered.into_iter().skip(start).take(limit).map(|row| item_from_row(directory, row)).collect();
  let end = start.saturating_add(limit);
  Ok(Page { next: (end < total).then_some(end), items, total, folders })
}
