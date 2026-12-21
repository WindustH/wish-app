//! Read-through directory links backed by `management.sqlite`. Browsing never copies files or mutates the source directory.
use super::*;
use crate::storage::management::ManagementStore;
use std::path::{Component, PathBuf};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Link {
  pub path: String,
  pub name: Option<String>,
  pub parent: Option<String>,
}

#[derive(Serialize)]
pub struct Child {
  pub path: String,
  pub name: String,
  pub display_name: Option<String>,
  pub directory: bool,
  pub byte_count: u64,
}

#[derive(Serialize)]
pub struct Page {
  pub items: Vec<Child>,
  pub next: Option<String>,
}

fn io(error: std::io::Error) -> RepositoryError {
  if error.kind() == std::io::ErrorKind::NotFound {
    RepositoryError::not_found()
  } else {
    RepositoryError::internal(error)
  }
}

pub fn create(
  management: &ManagementStore,
  owner: &str,
  input: Link,
) -> Result<Folder, RepositoryError> {
  if !Path::new(&input.path).is_absolute() {
    return Err(RepositoryError::invalid("linked folder path must be absolute"));
  }
  let path = std::fs::canonicalize(&input.path).map_err(io)?;
  if !path.is_dir() {
    return Err(RepositoryError::invalid("path is not a directory"));
  }
  let path = path.to_str().ok_or_else(|| RepositoryError::invalid("path must be UTF-8"))?;
  let name = folders::name(
    input
      .name
      .as_deref()
      .unwrap_or_else(|| Path::new(path).file_name().and_then(|n| n.to_str()).unwrap_or("Root")),
  )?;
  management.create_library_folder(
    owner,
    name,
    input.parent,
    Some(path.into()),
    input.name.is_none(),
  )
}

fn folder(management: &ManagementStore, owner: &str, id: &str) -> Result<Folder, RepositoryError> {
  management
    .get_library_folder(owner, id)?
    .filter(|f| f.linked_path.is_some())
    .ok_or_else(RepositoryError::not_found)
}

fn resolve(folder: &Folder, relative: &str) -> Result<PathBuf, RepositoryError> {
  let path = Path::new(relative);
  if relative.len() > 4096
    || (!relative.is_empty()
      && relative.split('/').any(|part| part.is_empty() || part == "." || part == ".."))
    || path.components().any(|part| !matches!(part, Component::Normal(_)))
  {
    return Err(RepositoryError::invalid("invalid linked folder relative path"));
  }
  let root = Path::new(folder.linked_path.as_deref().ok_or_else(RepositoryError::not_found)?);
  // The saved canonical root is the boundary, including after a symlink is replaced.
  let resolved = std::fs::canonicalize(root.join(path)).map_err(io)?;
  if !resolved.starts_with(root) {
    return Err(RepositoryError::invalid("path leaves linked folder"));
  }
  Ok(resolved)
}

pub fn file(
  management: &ManagementStore,
  owner: &str,
  id: &str,
  relative: &str,
) -> Result<(String, Option<String>), RepositoryError> {
  let folder = folder(management, owner, id)?;
  let path = resolve(&folder, relative)?;
  if !path.is_file() {
    return Err(RepositoryError::invalid("path is not a regular file"));
  }
  Ok((
    path.to_str().ok_or_else(|| RepositoryError::invalid("path must be UTF-8"))?.into(),
    folder.aliases.get(relative).cloned(),
  ))
}

pub fn list(
  management: &ManagementStore,
  owner: &str,
  id: &str,
  relative: &str,
  after: Option<&str>,
  limit: usize,
) -> Result<Page, RepositoryError> {
  if !(1..=200).contains(&limit) {
    return Err(RepositoryError::invalid("limit must be between 1 and 200"));
  }
  let folder = folder(management, owner, id)?;
  let path = resolve(&folder, relative)?;
  // Filter before counting a page; inaccessible links must not hide later valid children.
  // Retain only a page plus one entry, even when the directory itself is very large.
  let mut children: BTreeMap<String, (Child, Option<String>)> = BTreeMap::new();
  for entry in std::fs::read_dir(path).map_err(io)? {
    let entry = entry.map_err(io)?;
    let Ok(name) = entry.file_name().into_string() else { continue };
    if after.is_some_and(|cursor| name.as_str() <= cursor)
      || (children.len() > limit
        && children.last_key_value().is_some_and(|(last, _)| &name >= last))
    {
      continue;
    }
    let child_path = if relative.is_empty() { name.clone() } else { format!("{relative}/{name}") };
    let Ok(resolved) = resolve(&folder, &child_path) else { continue };
    let Ok(metadata) = std::fs::metadata(&resolved) else { continue };
    if !metadata.is_file() && !metadata.is_dir() {
      continue;
    }
    let linked_id = resolved
      .to_str()
      .filter(|_| metadata.is_file())
      .map(crate::storage::resources::linked::id_for_path);
    let alias = folder.aliases.get(&child_path).cloned();
    children.insert(
      name.clone(),
      (
        Child {
          display_name: alias,
          path: child_path,
          name,
          directory: metadata.is_dir(),
          byte_count: metadata.len(),
        },
        linked_id,
      ),
    );
    if children.len() > limit + 1 {
      children.pop_last();
    }
  }
  let more = children.len() > limit;
  if more {
    children.pop_last();
  }
  let next = more.then(|| children.last_key_value().map(|(name, _)| name.clone())).flatten();
  let file_ids: Vec<String> = children.values().filter_map(|(_, id)| id.clone()).collect();
  let resource_names = management.resource_display_names(owner, &file_ids)?;
  let items = children
    .into_values()
    .map(|(mut child, linked_id)| {
      if let Some(id) = linked_id
        && let Some(name) = resource_names.get(&id)
      {
        child.display_name = Some(name.clone());
      }
      child
    })
    .collect();
  Ok(Page { items, next })
}

pub fn rename(
  management: &ManagementStore,
  owner: &str,
  id: &str,
  relative: &str,
  name: &str,
) -> Result<(), RepositoryError> {
  let name = display_name(name)?;
  if relative.is_empty() {
    return Err(RepositoryError::invalid("supply a child path"));
  }
  let folder = folder(management, owner, id)?;
  let path = resolve(&folder, relative)?;
  let linked_resource_id = if path.is_file() {
    let path = path.to_str().ok_or_else(|| RepositoryError::invalid("path must be UTF-8"))?;
    Some(crate::storage::resources::linked::id_for_path(path))
  } else {
    None
  };
  management.rename_linked_folder_child(owner, id, relative, name, linked_resource_id.as_deref())
}
