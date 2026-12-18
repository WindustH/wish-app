//! Uploads and reads attachments owned by a session.
use super::{
  app::App,
  error::{ApplicationError, blocking},
};
pub use crate::storage::blobs::Blob;
use crate::storage::{
  blobs,
  management::{ManagementStore, blobs::BlobKind},
};
use serde::Serialize;
use std::{path::Path, sync::Arc};
/// An existence probe must not initialize files. A cold SessionSlot initializes its Library
/// while holding the session opening lock, the same lock acquired by release preparation.
pub(super) async fn require_owner(app: &Arc<App>, id: &str) -> Result<(), ApplicationError> {
  let management = app.management.clone();
  let id = id.to_owned();
  super::error::blocking(move || {
    if !management.exists(&id)? {
      return Err(ApplicationError::not_found());
    }
    Ok(())
  })
  .await
}
/// Metadata changes (and catalog reads which register aliases) publish alongside uploads.
/// Move the lease into the blocking job: dropping an HTTP future cannot cancel a disk write.
async fn with_library<T: Send + 'static>(
  app: &Arc<App>,
  owner: &str,
  operation: impl FnOnce(&ManagementStore, &str, &Path) -> Result<T, ApplicationError> + Send + 'static,
) -> Result<T, ApplicationError> {
  let slot = match app.cached_session(owner).await {
    Some(slot) => slot,
    None => {
      // Do not start a cold Session just to browse or organize files. Release takes this
      // same lock before it examines the slot; recheck after waiting for an opener.
      let opening = app.lock_session_open(owner).await;
      if let Some(slot) = app.cached_session(owner).await {
        slot
      } else {
        let app = app.clone();
        let id = owner.to_owned();
        return blocking(move || {
          let _opening = opening;
          if !app.management.exists(&id)? {
            return Err(ApplicationError::not_found());
          }
          operation(&app.management, &id, &app.data_dir.blobs(&id))
        })
        .await;
      }
    }
  };
  let publication = slot.publication().await?;
  let id = owner.to_owned();
  blocking(move || {
    let _publication = publication;
    slot.require_live()?;
    operation(&slot.management, &id, &slot.blob_dir)
  })
  .await
}
#[derive(Serialize)]
pub struct BlobMetadata {
  #[serde(skip_serializing_if = "Option::is_none")]
  elicit_id: Option<uuid::Uuid>,
  id: String,
  mime_type: String,
  byte_count: usize,
  version: String,
  folder: Option<String>,
  #[serde(flatten)]
  library: blobs::library::Entry,
}

pub async fn upload_stream<S, B, E>(
  app: &Arc<App>,
  owner: &str,
  stream: S,
  temporary: bool,
  name: Option<String>,
) -> Result<Blob, ApplicationError>
where
  S: futures_util::Stream<Item = Result<B, E>>,
  B: AsRef<[u8]>,
  E: std::fmt::Display,
{
  upload_published(app, owner, stream, temporary, name, None, None).await
}

pub(crate) async fn upload_published<S, B, E>(
  app: &Arc<App>,
  owner: &str,
  stream: S,
  temporary: bool,
  name: Option<String>,
  publication: Option<super::session::BlobPublication>,
  previous_chat: Option<String>,
) -> Result<Blob, ApplicationError>
where
  S: futures_util::Stream<Item = Result<B, E>>,
  B: AsRef<[u8]>,
  E: std::fmt::Display,
{
  app.lifecycle.require_open()?;
  if name.as_ref().is_some_and(|name| name.len() > 1024) {
    return Err(ApplicationError::invalid("file name exceeds 1024 bytes"));
  }
  if let Some(previous) = &previous_chat
    && (temporary || !blobs::is_blob_id(previous))
  {
    return Err(ApplicationError::invalid("invalid previous side chat"));
  }
  let directory = app.data_dir.blobs(owner);
  let slot = app.get_session(owner).await?;
  let publication = match publication {
    Some(guard) => guard,
    None => Arc::new(slot.publication().await?),
  };
  slot.require_live()?;
  let blob =
    blobs::save_upload_stream(&app.management, owner, &directory, stream, blobs::MAX_UPLOAD_BYTES)
      .await?;
  if let Some(previous) = &previous_chat {
    if blob.mime_type != blobs::SIDE_CHAT_MIME {
      return Err(ApplicationError::invalid("expected side chat document"));
    }
    // Only an append to the same conversation may retire a visible library entry.
    // A deleted parent is harmless: the next snapshot stands alone.
    let parent = directory.join(previous);
    if parent.try_exists().map_err(ApplicationError::internal)? {
      let old = read_chat(&parent).await?;
      let new = read_chat(&directory.join(&blob.id)).await?;
      if old.id != new.id || !new.turns.starts_with(&old.turns) {
        return Err(ApplicationError::invalid("side chat history mismatch"));
      }
    }
  }
  let id = blob.id.clone();
  let owner_id = owner.to_owned();
  super::error::blocking(move || {
    let _publication = publication;
    slot.require_live()?;
    slot.aliases.blob(&id)?;
    if let Some(previous) = previous_chat {
      return Ok(slot.management.publish_side_chat(&owner_id, &id, &previous, name)?);
    }
    Ok(blobs::library::record_upload(&slot.management, &owner_id, &id, name, temporary)?)
  })
  .await?;
  Ok(blob)
}
#[derive(serde::Deserialize)]
struct ChatSnapshot {
  id: uuid::Uuid,
  turns: Vec<serde_json::Value>,
}
async fn read_chat(path: &Path) -> Result<ChatSnapshot, ApplicationError> {
  let bytes = crate::utils::bounded_file::read(path, 8 * 1024 * 1024)
    .await
    .map_err(|_| ApplicationError::invalid("cannot read side chat"))?;
  if !bytes.starts_with(blobs::SIDE_CHAT_PREFIX) {
    return Err(ApplicationError::invalid("invalid side chat"));
  }
  crate::utils::blocking::cpu(move || serde_json::from_slice(&bytes))
    .await
    .map_err(ApplicationError::internal)?
    .map_err(|_| ApplicationError::invalid("invalid side chat"))
}

pub async fn link(
  app: &Arc<App>,
  owner: &str,
  path: &str,
  temporary: bool,
) -> Result<Blob, ApplicationError> {
  app.lifecycle.require_open()?;
  let input = path.to_owned();
  let slot = app.get_session(owner).await?;
  let publication = slot.publication().await?;
  let aliases = slot.aliases.clone();
  let path = super::error::blocking(move || aliases.expand(&input)).await?;
  slot.require_live()?;
  let blob = blobs::linked::register(&app.management, owner, &path).await?;
  let id = blob.id.clone();
  let owner_id = owner.to_owned();
  let name = std::path::Path::new(&blob.path).file_name().map(|s| s.to_string_lossy().into_owned());
  super::error::blocking(move || {
    let _publication = publication;
    slot.require_live()?;
    slot.aliases.blob(&id)?;
    Ok(blobs::library::record_upload(&slot.management, &owner_id, &id, name, temporary)?)
  })
  .await?;
  Ok(blob)
}

pub async fn item(
  app: &Arc<App>,
  owner: &str,
  blob: &str,
) -> Result<blobs::catalog::Item, ApplicationError> {
  if !blobs::is_blob_id(blob) {
    return Err(ApplicationError::not_found());
  }
  let blob = blob.to_owned();
  with_library(app, owner, move |management, owner, directory| {
    let item = blobs::catalog::get(management, owner, directory, &blob)?
      .ok_or_else(ApplicationError::not_found)?;
    let aliases = super::env_aliases::Aliases::open(directory)?;
    aliases.blob(&item.id)?;
    Ok(item)
  })
  .await
}

pub async fn list(
  app: &Arc<App>,
  owner: &str,
  start: usize,
  limit: usize,
  include_hidden: bool,
) -> Result<blobs::catalog::Page, ApplicationError> {
  list_in(app, owner, start, limit, include_hidden, None).await
}
pub async fn list_in(
  app: &Arc<App>,
  owner: &str,
  start: usize,
  limit: usize,
  include_hidden: bool,
  folder: Option<String>,
) -> Result<blobs::catalog::Page, ApplicationError> {
  super::pagination::validate_limit(limit, 200)?;
  if start > i64::MAX as usize {
    return Err(ApplicationError::invalid("start is too large"));
  }
  with_library(app, owner, move |management, owner, directory| {
    let page = if let Some(folder) = folder {
      blobs::catalog::list_in(
        management,
        owner,
        directory,
        start,
        limit,
        include_hidden,
        Some(&folder),
      )?
    } else {
      blobs::catalog::list(management, owner, directory, start, limit, include_hidden)?
    };
    let aliases = super::env_aliases::Aliases::open(directory)?;
    aliases.register(&page.items.iter().map(|item| item.id.clone()).collect::<Vec<_>>(), &[])?;
    Ok(page)
  })
  .await
}
pub async fn create_folder(
  app: &Arc<App>,
  owner: &str,
  input: blobs::library::FolderInput,
) -> Result<blobs::library::Folder, ApplicationError> {
  app.lifecycle.require_open()?;
  with_library(app, owner, move |management, owner, _| {
    Ok(blobs::library::create_folder(management, owner, input)?)
  })
  .await
}
pub async fn rename_folder(
  app: &Arc<App>,
  owner: &str,
  id: String,
  name: String,
) -> Result<blobs::library::Folder, ApplicationError> {
  app.lifecycle.require_open()?;
  with_library(app, owner, move |management, owner, _| {
    Ok(blobs::library::rename_folder(management, owner, &id, &name)?)
  })
  .await
}
pub async fn delete_folder(
  app: &Arc<App>,
  owner: &str,
  id: String,
) -> Result<(), ApplicationError> {
  app.lifecycle.require_open()?;
  with_library(app, owner, move |management, owner, _| {
    Ok(blobs::library::delete_folder(management, owner, &id)?)
  })
  .await
}
pub async fn move_library_items(
  app: &Arc<App>,
  owner: &str,
  input: blobs::library::FolderMove,
) -> Result<(), ApplicationError> {
  app.lifecycle.require_open()?;
  with_library(app, owner, move |management, owner, _| {
    Ok(blobs::library::move_items(management, owner, input)?)
  })
  .await
}
pub async fn update_library(
  app: &Arc<App>,
  owner: &str,
  blob: &str,
  patch: blobs::library::Patch,
) -> Result<blobs::library::Entry, ApplicationError> {
  app.lifecycle.require_open()?;
  let blob = blob.to_owned();
  with_library(app, owner, move |management, owner, _| {
    if !blobs::catalog::contains(management, owner, &blob)? {
      return Err(ApplicationError::not_found());
    }
    Ok(blobs::library::update(management, owner, &blob, patch)?)
  })
  .await
}
pub async fn delete(app: &Arc<App>, owner: &str, blob: &str) -> Result<(), ApplicationError> {
  app.lifecycle.require_open()?;
  if !blobs::is_blob_id(blob) {
    return Err(ApplicationError::not_found());
  }
  let directory = app.data_dir.blobs(owner);
  let blob = blob.to_owned();
  let slot = app.get_session(owner).await?;
  let owner = owner.to_owned();
  slot.check_admission()?;
  let publication = slot.blob_publication.clone().try_write_owned().map_err(|_| {
    ApplicationError::conflict("files are being added to this session")
      .with_code("session.files_pending")
  })?;
  super::error::blocking(move || {
    let _publication = publication;
    slot.require_live()?;
    let slot_app = slot.app.clone();
    let management = slot.management.clone();
    slot.sender.with_media_dependencies(move |images| {
      if images.contains(&blob) {
        return Err(ApplicationError::conflict("This image is required by the current or standby generation, or a pending message; hide it from the Library instead"));
      }
      blobs::library::delete(&management, &owner, &directory, &blob)?;
      if let Some(app) = slot_app.upgrade() { app.previews.revoke(&owner, Some(&blob)); }
      Ok(())
    })?
  }).await
}
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum LibraryBatchAction {
  Delete,
  Hide,
  Show,
  Pin,
  Unpin,
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LibraryBatchRequest {
  pub ids: Vec<String>,
  pub action: LibraryBatchAction,
}

pub async fn batch_library(
  app: &Arc<App>,
  owner: &str,
  input: LibraryBatchRequest,
) -> Result<serde_json::Value, ApplicationError> {
  app.lifecycle.require_open()?;
  if input.ids.is_empty() || input.ids.len() > 500 {
    return Err(ApplicationError::invalid("ids must contain between 1 and 500 items"));
  }
  let mut seen = std::collections::HashSet::with_capacity(input.ids.len());
  let ids: Vec<String> = input.ids.into_iter().filter(|id| seen.insert(id.clone())).collect();

  if input.action == LibraryBatchAction::Delete {
    let directory = app.data_dir.blobs(owner);
    let slot = app.get_session(owner).await?;
    let owner = owner.to_owned();
    slot.check_admission()?;
    let publication = slot.blob_publication.clone().try_write_owned().map_err(|_| {
      ApplicationError::conflict("files are being added to this session")
        .with_code("session.files_pending")
    })?;
    return super::error::blocking(move || {
      let _publication = publication;
      slot.require_live()?;
      let slot_app = slot.app.clone();
      let management = slot.management.clone();
      slot.sender.with_media_dependencies(move |images| {
        let mut failed = Vec::new();
        let mut deletable = Vec::new();
        for id in ids {
          if !blobs::is_blob_id(&id) {
            let err = ApplicationError::not_found();
            failed.push(err.batch_failure(id));
          } else if images.contains(&id) {
            let err = ApplicationError::conflict("This image is required by the current or standby generation, or a pending message; hide it from the Library instead").with_code("library.image_in_use");
            failed.push(err.batch_failure(id));
          } else {
            deletable.push(id);
          }
        }
        let mut succeeded = Vec::new();
        if !deletable.is_empty() {
          let (deleted, delete_failed) =
            blobs::library::delete_batch(&management, &owner, &directory, &deletable)?;
          let upgraded = slot_app.upgrade();
          for id in deleted {
            if let Some(app) = &upgraded {
              app.previews.revoke(&owner, Some(&id));
            }
            succeeded.push(serde_json::json!({ "id": id }));
          }
          for (id, error) in delete_failed {
            let err: ApplicationError = error.into();
            failed.push(err.batch_failure(id));
          }
        }
        Ok(serde_json::json!({ "succeeded": succeeded, "failed": failed }))
      })?
    })
    .await;
  }

  let patch = match input.action {
    LibraryBatchAction::Hide => {
      blobs::library::Patch { visible: Some(false), pinned: None, display_name: None }
    }
    LibraryBatchAction::Show => {
      blobs::library::Patch { visible: Some(true), pinned: None, display_name: None }
    }
    LibraryBatchAction::Pin => {
      blobs::library::Patch { visible: None, pinned: Some(true), display_name: None }
    }
    LibraryBatchAction::Unpin => {
      blobs::library::Patch { visible: None, pinned: Some(false), display_name: None }
    }
    LibraryBatchAction::Delete => unreachable!(),
  };
  with_library(app, owner, move |management, owner, _| {
    let (updated, update_failed) = blobs::library::update_batch(management, owner, &ids, patch)?;
    let succeeded: Vec<serde_json::Value> = updated
      .into_iter()
      .map(|(id, entry)| serde_json::json!({ "id": id, "entry": entry }))
      .collect();
    let failed: Vec<serde_json::Value> = update_failed
      .into_iter()
      .map(|(id, error)| {
        let err: ApplicationError = error.into();
        err.batch_failure(id)
      })
      .collect();
    Ok(serde_json::json!({ "succeeded": succeeded, "failed": failed }))
  })
  .await
}

pub enum BlobContent {
  File(tokio::fs::File),
  Bytes(Vec<u8>),
}
pub struct BlobReader {
  pub(super) path: std::path::PathBuf,
  pub content: BlobContent,
  pub length: u64,
  pub mime_type: String,
  pub version: String,
}
pub async fn open(app: &Arc<App>, owner: &str, blob: &str) -> Result<BlobReader, ApplicationError> {
  use tokio::io::{AsyncReadExt, AsyncSeekExt};
  require_owner(app, owner).await?;
  if !blobs::is_blob_id(blob) {
    return Err(ApplicationError::not_found());
  }
  let management = app.management.clone();
  let owner_id = owner.to_owned();
  let blob_id = blob.to_owned();
  let record = blocking(move || Ok(management.get_blob(&owner_id, &blob_id)?))
    .await?
    .ok_or_else(ApplicationError::not_found)?;
  if record.kind == BlobKind::Website {
    let url = record.url.unwrap_or_default();
    let payload =
      format!("{}00000000-0000-0000-0000-000000000000\n{url}", blobs::WEBSITE_PREFIX).into_bytes();
    let length = payload.len() as u64;
    let version = format!("\"{blob}-{length}-{}\"", record.modified_at);
    return Ok(BlobReader {
      path: std::path::PathBuf::new(),
      content: BlobContent::Bytes(payload),
      length,
      mime_type: blobs::WEBSITE_MIME.into(),
      version,
    });
  }
  let path =
    blobs::linked::resolve(&app.management, owner, &app.data_dir.blobs(owner), blob).await?;
  let mut file = tokio::fs::File::open(&path).await.map_err(|error| {
    if error.kind() == std::io::ErrorKind::NotFound {
      ApplicationError::not_found()
    } else {
      ApplicationError::internal(error)
    }
  })?;
  let metadata = file.metadata().await.map_err(ApplicationError::internal)?;
  let length = metadata.len();
  let modified = metadata
    .modified()
    .ok()
    .and_then(|at| at.duration_since(std::time::UNIX_EPOCH).ok())
    .map(|at| at.as_nanos())
    .unwrap_or(0);
  let version = format!("\"{blob}-{length}-{modified}\"");
  let mime_type = if super::elicit::linked_id(&app.data_dir.blobs(owner), &path, blob).is_some() {
    super::elicit::MIME.into()
  } else if record.kind == BlobKind::Link {
    let mut prefix = [0; 512];
    let count = file.read(&mut prefix).await.map_err(ApplicationError::internal)?;
    file.rewind().await.map_err(ApplicationError::internal)?;
    blobs::sniff_mime_type(&prefix[..count]).into()
  } else {
    record.mime_type
  };
  Ok(BlobReader { content: BlobContent::File(file), length, mime_type, version, path })
}
pub async fn metadata(
  app: &Arc<App>,
  owner: &str,
  blob: &str,
) -> Result<BlobMetadata, ApplicationError> {
  let item = open(app, owner, blob).await?;
  let id = blob.to_owned();
  let (library, folder) = with_library(app, owner, move |management, owner, _| {
    Ok(blobs::library::item(management, owner, &id)?)
  })
  .await?;
  Ok(BlobMetadata {
    elicit_id: super::elicit::linked_id(&app.data_dir.blobs(owner), &item.path, blob),
    id: blob.into(),
    mime_type: item.mime_type,
    byte_count: usize::try_from(item.length).map_err(ApplicationError::internal)?,
    version: item.version,
    folder,
    library,
  })
}

/// Stage bytes under a submission UUID without creating or publishing an empty session.
/// Content-addressed names make retries reuse the same file; acceptance adopts this directory.
pub async fn upload_draft_stream<S, B, E>(
  app: &Arc<App>,
  request_id: &str,
  stream: S,
) -> Result<Blob, ApplicationError>
where
  S: futures_util::Stream<Item = Result<B, E>>,
  B: AsRef<[u8]>,
  E: std::fmt::Display,
{
  app.lifecycle.require_open()?;
  let id = uuid::Uuid::parse_str(request_id)
    .map_err(|_| ApplicationError::invalid("draft request_id must be a UUID"))?
    .to_string();
  super::draft_uploads::upload_stream(app, id, stream).await
}
