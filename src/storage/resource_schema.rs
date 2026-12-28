//! Library value types and invariants shared by SQLite and file publication.
use super::repository_error::RepositoryError;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
pub use wish_core::storage::blobs::is_blob_id as is_resource_id;
pub(crate) const SIDE_CHAT_MIME: &str = "application/vnd.wish.side-chat+json";
pub(crate) const WEBSITE_MIME: &str = "application/vnd.wish.website";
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

pub(in crate::storage) type BatchOutcome<T> = (Vec<T>, Vec<(String, RepositoryError)>);

pub fn display_name(value: &str) -> Result<String, RepositoryError> {
  let value = value.trim();
  if value.is_empty() || value.len() > 1024 || value.chars().any(char::is_control) {
    return Err(RepositoryError::invalid(
      "display name must be 1–1024 bytes without control characters",
    ));
  }
  Ok(value.to_owned())
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Bookmark {
  pub id: String,
  pub seq: u64,
  pub block: Option<usize>,
  pub start: Option<usize>,
  pub end: Option<usize>,
  pub text: String,
  pub name: String,
  pub created_at: u64,
}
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
