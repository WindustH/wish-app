//! Durable, owner-local pointers into conversation history; never sent to the model.
use super::*;
use crate::storage::management::ManagementStore;

pub use crate::storage::resource_schema::Bookmark;

pub fn list(management: &ManagementStore, owner: &str) -> Result<Vec<Bookmark>, RepositoryError> {
  management.list_bookmarks(owner)
}

pub fn add(
  management: &ManagementStore,
  owner: &str,
  bookmark: Bookmark,
) -> Result<Bookmark, RepositoryError> {
  management.add_bookmark(owner, bookmark)
}

pub fn rename(
  management: &ManagementStore,
  owner: &str,
  id: &str,
  name: &str,
) -> Result<Bookmark, RepositoryError> {
  let name = display_name(name)?;
  management.rename_bookmark(owner, id, name)
}

pub fn delete(management: &ManagementStore, owner: &str, id: &str) -> Result<(), RepositoryError> {
  management.delete_bookmark(owner, id)
}
