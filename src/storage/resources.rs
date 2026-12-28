//! A session's resource store: real uploaded/stored file bytes live on disk at
//! `<data_dir>/resources/<owner_id>/<sha256>` (content-addressed), while all metadata—including
//! local file links, websites, virtual folders and bookmarks—lives in `management.sqlite`.
use crate::storage::{
  management::{ManagementStore, resources::ResourceKind},
  repository_error::RepositoryError,
};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::path::{Path, PathBuf};
pub mod catalog;
pub mod library;
pub mod linked;
pub const MAX_UPLOAD_BYTES: usize = 1024 * 1024 * 1024;

/// A resource's API/wire description (file, local link, or website).
#[derive(Clone, Serialize, Deserialize)]
pub struct Resource {
  pub id: String,
  pub mime_type: String,
  pub byte_count: usize,
  /// Where a file/link is on disk for shell commands; empty for SQLite-only websites.
  pub path: String,
  #[serde(default, skip_serializing_if = "std::ops::Not::not")]
  pub linked: bool,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub url: Option<String>,
}

pub use super::resource_schema::is_resource_id;
pub(crate) use super::resource_schema::{SIDE_CHAT_MIME, WEBSITE_MIME};
pub use wish_core::storage::blobs::blob_id as resource_id;

/// Stores an upload on disk and records its metadata in `management.sqlite`.
pub async fn save_upload(
  management: &ManagementStore,
  owner: &str,
  directory: &Path,
  body: &[u8],
) -> Result<Resource, RepositoryError> {
  save_upload_stream(
    management,
    owner,
    directory,
    futures_util::stream::once(async { Ok::<_, std::io::Error>(body) }),
    MAX_UPLOAD_BYTES,
  )
  .await
}

/// Hash and stage an upload incrementally. Cancellation drops the unpublished temporary file.
pub async fn save_upload_stream<S, B, E>(
  management: &ManagementStore,
  owner: &str,
  directory: &Path,
  stream: S,
  limit: usize,
) -> Result<Resource, RepositoryError>
where
  S: futures_util::Stream<Item = Result<B, E>>,
  B: AsRef<[u8]>,
  E: std::fmt::Display,
{
  stage_upload(directory, stream, limit).await?.publish(management, owner).await
}
struct Remove(PathBuf);
impl Drop for Remove {
  fn drop(&mut self) {
    let _ = std::fs::remove_file(&self.0);
  }
}
pub(crate) struct StagedUpload {
  temporary: Remove,
  path: PathBuf,
  id: String,
  count: usize,
  mime_type: String,
}
impl StagedUpload {
  pub(crate) fn path(&self) -> &Path {
    &self.temporary.0
  }
  pub(crate) fn mime_type(&self) -> &str {
    &self.mime_type
  }
  pub(crate) async fn publish(
    self,
    management: &ManagementStore,
    owner: &str,
  ) -> Result<Resource, RepositoryError> {
    let Self { temporary, path, id, count, mime_type } = self;
    tokio::fs::rename(&temporary.0, &path).await.map_err(RepositoryError::internal)?;
    let canonical = tokio::fs::canonicalize(&path)
      .await
      .map_err(RepositoryError::internal)?
      .to_string_lossy()
      .into_owned();

    crate::utils::blocking_section(|| {
      management.upsert_file_resource(owner, &id, &mime_type, count as u64)
    })?;
    Ok(Resource { id, mime_type, byte_count: count, path: canonical, linked: false, url: None })
  }
}
pub(crate) async fn stage_upload<S, B, E>(
  directory: &Path,
  stream: S,
  limit: usize,
) -> Result<StagedUpload, RepositoryError>
where
  S: futures_util::Stream<Item = Result<B, E>>,
  B: AsRef<[u8]>,
  E: std::fmt::Display,
{
  use futures_util::StreamExt;
  use tokio::io::AsyncWriteExt;
  tokio::fs::create_dir_all(directory).await.map_err(RepositoryError::internal)?;
  let name = directory.join(format!(".{}.tmp", uuid::Uuid::new_v4()));
  let mut options = tokio::fs::OpenOptions::new();
  options.write(true).create_new(true);
  #[cfg(unix)]
  options.mode(0o600);
  let temporary; // Drop the open file before removing its path on cancellation.
  let mut file = options.open(&name).await.map_err(RepositoryError::internal)?;
  temporary = Remove(name);
  let mut hash = Sha256::new();
  let mut count = 0usize;
  let mut prefix = Vec::new();
  futures_util::pin_mut!(stream);
  while let Some(chunk) = stream.next().await {
    let chunk = chunk.map_err(RepositoryError::internal)?;
    let bytes = chunk.as_ref();
    count = count.saturating_add(bytes.len());
    if count > limit.min(MAX_UPLOAD_BYTES) {
      return Err(RepositoryError::invalid("file exceeds upload or pending draft size limit"));
    }
    prefix.extend_from_slice(&bytes[..bytes.len().min(512 - prefix.len())]);
    hash.update(bytes);
    file.write_all(bytes).await.map_err(RepositoryError::internal)?;
  }
  file.sync_all().await.map_err(RepositoryError::internal)?;
  drop(file);
  let id = hex::encode(hash.finalize());
  let path = directory.join(&id);
  Ok(StagedUpload { temporary, path, id, count, mime_type: sniff_mime_type(&prefix).to_owned() })
}

pub(crate) const ELICIT_MIME: &str = "application/vnd.wish.elicit+json";
// Prefix is part of the JSON object, not a filename convention. The viewer validates all turns.
pub(crate) const SIDE_CHAT_PREFIX: &[u8] = br#"{"format":"wish.side-chat/1","#;
pub(crate) const WEBSITE_PREFIX: &str = "Wish-Website/1\n";

/// Store a live development website purely in SQLite (no disk file or sidecar).
pub(crate) fn save_website(
  management: &ManagementStore,
  owner: &str,
  url: &str,
  name: String,
  parent: Option<String>,
) -> Result<Resource, RepositoryError> {
  let seed = format!("{WEBSITE_PREFIX}{}\n{url}", uuid::Uuid::new_v4());
  let id = resource_id(seed.as_bytes());
  let record = management.create_website_resource(owner, &id, url, name, parent)?;
  Ok(Resource {
    id: record.resource_id,
    mime_type: record.mime_type,
    byte_count: 0,
    path: String::new(),
    linked: false,
    url: record.url,
  })
}

/// Detect media and UTF-8 text consistently for uploads, catalogs and downloads.
pub(crate) fn sniff_mime_type(bytes: &[u8]) -> &'static str {
  if bytes.starts_with(SIDE_CHAT_PREFIX) {
    return SIDE_CHAT_MIME;
  }
  crate::utils::image_format::supported_mime(bytes)
    .or_else(|| crate::utils::media_format::mime(bytes))
    .unwrap_or_else(|| {
      let text = std::str::from_utf8(bytes).or_else(|error| {
        if error.error_len().is_none() {
          std::str::from_utf8(&bytes[..error.valid_up_to()])
        } else {
          Err(error)
        }
      });
      if text
        .is_ok_and(|text| text.chars().all(|c| !c.is_control() || matches!(c, '\n' | '\r' | '\t')))
      {
        "text/plain"
      } else {
        "application/octet-stream"
      }
    })
}

/// Read a resource's description from SQLite (re-statting live linked files on disk).
pub async fn read_description(
  management: &ManagementStore,
  owner: &str,
  directory: &Path,
  id: &str,
) -> Result<Resource, RepositoryError> {
  let record = crate::utils::blocking_section(|| management.get_resource(owner, id))?
    .ok_or_else(RepositoryError::not_found)?;
  match record.kind {
    ResourceKind::Link => {
      let path = record.source_path.as_deref().ok_or_else(RepositoryError::not_found)?;
      linked::describe(&record.resource_id, path).await
    }
    ResourceKind::File => {
      let path = directory.join(&record.resource_id);
      let canonical = tokio::fs::canonicalize(&path)
        .await
        .map_err(|_| RepositoryError::not_found())?
        .to_string_lossy()
        .into_owned();
      Ok(Resource {
        id: record.resource_id,
        mime_type: record.mime_type,
        byte_count: usize::try_from(record.byte_count).map_err(RepositoryError::internal)?,
        path: canonical,
        linked: false,
        url: None,
      })
    }
    ResourceKind::Website => Ok(Resource {
      id: record.resource_id,
      mime_type: record.mime_type,
      byte_count: 0,
      path: String::new(),
      linked: false,
      url: record.url,
    }),
  }
}

pub fn save_input_bytes(
  management: &ManagementStore,
  owner: &str,
  directory: &Path,
  bytes: &[u8],
) -> Result<PathBuf, RepositoryError> {
  let id = resource_id(bytes);
  let path = write_input(directory, &id, bytes)?;
  management.insert_input_resource_if_absent(
    owner,
    &id,
    sniff_mime_type(bytes),
    bytes.len() as u64,
  )?;
  Ok(path)
}

fn write_input(directory: &Path, id: &str, bytes: &[u8]) -> Result<PathBuf, RepositoryError> {
  let path = directory.join(id);
  // Content-addressed resources are immutable; avoid rewriting every image on every model call.
  if std::fs::metadata(&path).is_ok_and(|meta| meta.len() == bytes.len() as u64) {
    return Ok(path);
  }
  std::fs::create_dir_all(directory)
    .and_then(|_| atomic_write_sync(&path, bytes))
    .map_err(|error| RepositoryError::Invalid(format!("save session media: {error}")))?;
  Ok(path)
}

pub use crate::utils::atomic_file::{write as atomic_write, write_sync as atomic_write_sync};
