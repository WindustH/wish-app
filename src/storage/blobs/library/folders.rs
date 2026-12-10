//! Owner-local virtual folders backed by `management.sqlite`. Moving links never relocates source files.
use super::*;
use crate::storage::management::ManagementStore;

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Folder {
  pub id: String,
  pub name: String,
  pub parent: Option<String>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub linked_path: Option<String>,
  #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
  pub(crate) aliases: BTreeMap<String, String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FolderInput {
  pub name: String,
  pub parent: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FolderMove {
  pub ids: Vec<String>,
  pub folder: Option<String>,
}

pub(super) fn name(value: &str) -> Result<String, RepositoryError> {
  let value = value.trim();
  if value.is_empty()
    || value.len() > 255
    || value == "."
    || value == ".."
    || value.chars().any(|c| c.is_control() || matches!(c, '/' | '\\'))
  {
    return Err(RepositoryError::invalid(
      "folder name must be 1–255 bytes without slashes or control characters",
    ));
  }
  Ok(value.into())
}

pub fn create_folder(
  management: &ManagementStore,
  owner: &str,
  input: FolderInput,
) -> Result<Folder, RepositoryError> {
  let name = name(&input.name)?;
  management.create_library_folder(owner, name, input.parent, None, false)
}

pub fn rename_folder(
  management: &ManagementStore,
  owner: &str,
  id: &str,
  value: &str,
) -> Result<Folder, RepositoryError> {
  let name = name(value)?;
  management.rename_library_folder(owner, id, name)
}

pub fn move_items(
  management: &ManagementStore,
  owner: &str,
  input: FolderMove,
) -> Result<(), RepositoryError> {
  management.move_library_items(owner, input.ids, input.folder)
}

/// Removing an empty organizational folder must never delete content implicitly.
pub fn delete_folder(
  management: &ManagementStore,
  owner: &str,
  id: &str,
) -> Result<(), RepositoryError> {
  management.delete_library_folder(owner, id)
}
