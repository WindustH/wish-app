//! Uploads and reads attachments owned by a session.
use super::{
  app::App,
  error::{ApplicationError, blocking},
};
pub use crate::storage::resources::Resource;
use crate::storage::{
  management::{ManagementStore, resources::ResourceKind},
  resources,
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
          operation(&app.management, &id, &app.data_dir.resources(&id))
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
    operation(&slot.management, &id, &slot.resource_dir)
  })
  .await
}
#[derive(Serialize)]
pub struct ResourceMetadata {
  #[serde(skip_serializing_if = "Option::is_none")]
  elicit_id: Option<uuid::Uuid>,
  id: String,
  mime_type: String,
  byte_count: usize,
  version: String,
  folder: Option<String>,
  #[serde(flatten)]
  library: resources::library::Entry,
}

pub async fn upload_stream<S, B, E>(
  app: &Arc<App>,
  owner: &str,
  stream: S,
  temporary: bool,
  name: Option<String>,
) -> Result<Resource, ApplicationError>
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
  publication: Option<super::session::ResourcePublication>,
  previous_chat: Option<String>,
) -> Result<Resource, ApplicationError>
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
    && (temporary || !resources::is_resource_id(previous))
  {
    return Err(ApplicationError::invalid("invalid previous side chat"));
  }
  let directory = app.data_dir.resources(owner);
  let slot = app.get_session(owner).await?;
  let publication = match publication {
    Some(guard) => guard,
    None => Arc::new(slot.publication().await?),
  };
  slot.require_live()?;
  let limit = if previous_chat.is_some() { 8 * 1024 * 1024 } else { resources::MAX_UPLOAD_BYTES };
  let staged = resources::stage_upload(&directory, stream, limit).await?;
  if let Some(previous) = &previous_chat {
    if staged.mime_type() != resources::SIDE_CHAT_MIME {
      return Err(ApplicationError::invalid("expected side chat document"));
    }
    // Only an append to the same conversation may retire a visible library entry.
    // A deleted parent is harmless: the next snapshot stands alone.
    let parent = directory.join(previous);
    let new = read_chat(staged.path()).await?;
    if tokio::fs::try_exists(&parent).await.map_err(ApplicationError::internal)? {
      let old = read_chat(&parent).await?;

      if old.id != new.id || !new.turns.starts_with(&old.turns) {
        return Err(ApplicationError::invalid("side chat history mismatch"));
      }
    }
  }
  let resource = staged.publish(&app.management, owner).await?;
  let id = resource.id.clone();
  let owner_id = owner.to_owned();
  super::error::blocking(move || {
    let _publication = publication;
    slot.require_live()?;
    slot.aliases.resource(&id)?;
    if let Some(previous) = previous_chat {
      return Ok(slot.management.publish_side_chat(&owner_id, &id, &previous, name)?);
    }
    Ok(resources::library::record_upload(&slot.management, &owner_id, &id, name, temporary)?)
  })
  .await?;
  Ok(resource)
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
  if !bytes.starts_with(resources::SIDE_CHAT_PREFIX) {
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
) -> Result<Resource, ApplicationError> {
  app.lifecycle.require_open()?;
  let input = path.to_owned();
  let slot = app.get_session(owner).await?;
  let publication = slot.publication().await?;
  let aliases = slot.aliases.clone();
  let path = super::error::blocking(move || aliases.expand(&input)).await?;
  slot.require_live()?;
  let resource = resources::linked::register(&app.management, owner, &path).await?;
  let id = resource.id.clone();
  let owner_id = owner.to_owned();
  let name =
    std::path::Path::new(&resource.path).file_name().map(|s| s.to_string_lossy().into_owned());
  super::error::blocking(move || {
    let _publication = publication;
    slot.require_live()?;
    slot.aliases.resource(&id)?;
    Ok(resources::library::record_upload(&slot.management, &owner_id, &id, name, temporary)?)
  })
  .await?;
  Ok(resource)
}

pub async fn item(
  app: &Arc<App>,
  owner: &str,
  resource: &str,
) -> Result<resources::catalog::Item, ApplicationError> {
  if !resources::is_resource_id(resource) {
    return Err(ApplicationError::not_found());
  }
  let resource = resource.to_owned();
  with_library(app, owner, move |management, owner, directory| {
    let item = resources::catalog::get(management, owner, directory, &resource)?
      .ok_or_else(ApplicationError::not_found)?;
    let aliases = super::env_aliases::Aliases::open(directory)?;
    aliases.resource(&item.id)?;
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
) -> Result<resources::catalog::Page, ApplicationError> {
  list_in(app, owner, start, limit, include_hidden, None).await
}
pub async fn list_in(
  app: &Arc<App>,
  owner: &str,
  start: usize,
  limit: usize,
  include_hidden: bool,
  folder: Option<String>,
) -> Result<resources::catalog::Page, ApplicationError> {
  super::pagination::validate_limit(limit, 200)?;
  if start > i64::MAX as usize {
    return Err(ApplicationError::invalid("start is too large"));
  }
  with_library(app, owner, move |management, owner, directory| {
    let page = if let Some(folder) = folder {
      resources::catalog::list_in(
        management,
        owner,
        directory,
        start,
        limit,
        include_hidden,
        Some(&folder),
      )?
    } else {
      resources::catalog::list(management, owner, directory, start, limit, include_hidden)?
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
  input: resources::library::FolderInput,
) -> Result<resources::library::Folder, ApplicationError> {
  app.lifecycle.require_open()?;
  with_library(app, owner, move |management, owner, _| {
    Ok(resources::library::create_folder(management, owner, input)?)
  })
  .await
}
pub async fn rename_folder(
  app: &Arc<App>,
  owner: &str,
  id: String,
  name: String,
) -> Result<resources::library::Folder, ApplicationError> {
  app.lifecycle.require_open()?;
  with_library(app, owner, move |management, owner, _| {
    Ok(resources::library::rename_folder(management, owner, &id, &name)?)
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
    Ok(resources::library::delete_folder(management, owner, &id)?)
  })
  .await
}
pub async fn move_library_items(
  app: &Arc<App>,
  owner: &str,
  input: resources::library::FolderMove,
) -> Result<(), ApplicationError> {
  app.lifecycle.require_open()?;
  with_library(app, owner, move |management, owner, _| {
    Ok(resources::library::move_items(management, owner, input)?)
  })
  .await
}
pub async fn update_library(
  app: &Arc<App>,
  owner: &str,
  resource: &str,
  patch: resources::library::Patch,
) -> Result<resources::library::Entry, ApplicationError> {
  app.lifecycle.require_open()?;
  let resource = resource.to_owned();
  with_library(app, owner, move |management, owner, _| {
    if !resources::catalog::contains(management, owner, &resource)? {
      return Err(ApplicationError::not_found());
    }
    Ok(resources::library::update(management, owner, &resource, patch)?)
  })
  .await
}
pub async fn delete(app: &Arc<App>, owner: &str, resource: &str) -> Result<(), ApplicationError> {
  app.lifecycle.require_open()?;
  if !resources::is_resource_id(resource) {
    return Err(ApplicationError::not_found());
  }
  let directory = app.data_dir.resources(owner);
  let resource = resource.to_owned();
  let slot = app.get_session(owner).await?;
  let owner = owner.to_owned();
  slot.check_admission()?;
  let publication = slot.resource_publication.clone().try_write_owned().map_err(|_| {
    ApplicationError::conflict("files are being added to this session")
      .with_code("session.files_pending")
  })?;
  super::error::blocking(move || {
    let _publication = publication;
    slot.require_live()?;
    let slot_app = slot.app.clone();
    let management = slot.management.clone();
    slot.sender.with_media_dependencies(move |images| {
      if images.contains(&resource) {
        return Err(ApplicationError::conflict("This image is required by the current or standby generation, or a pending message; hide it from the Library instead"));
      }
      resources::library::delete(&management, &owner, &directory, &resource)?;
      if let Some(app) = slot_app.upgrade() { app.previews.revoke(&owner, Some(&resource)); }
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
    let directory = app.data_dir.resources(owner);
    let slot = app.get_session(owner).await?;
    let owner = owner.to_owned();
    slot.check_admission()?;
    let publication = slot.resource_publication.clone().try_write_owned().map_err(|_| {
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
          if !resources::is_resource_id(&id) {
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
            resources::library::delete_batch(&management, &owner, &directory, &deletable)?;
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
      resources::library::Patch { visible: Some(false), pinned: None, display_name: None }
    }
    LibraryBatchAction::Show => {
      resources::library::Patch { visible: Some(true), pinned: None, display_name: None }
    }
    LibraryBatchAction::Pin => {
      resources::library::Patch { visible: None, pinned: Some(true), display_name: None }
    }
    LibraryBatchAction::Unpin => {
      resources::library::Patch { visible: None, pinned: Some(false), display_name: None }
    }
    LibraryBatchAction::Delete => unreachable!(),
  };
  with_library(app, owner, move |management, owner, _| {
    let (updated, update_failed) =
      resources::library::update_batch(management, owner, &ids, patch)?;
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

pub enum ResourceContent {
  File(tokio::fs::File),
  Bytes(Vec<u8>),
}
pub struct ResourceReader {
  pub(super) path: std::path::PathBuf,
  pub content: ResourceContent,
  pub length: u64,
  pub mime_type: String,
  pub version: String,
}
pub async fn open(
  app: &Arc<App>,
  owner: &str,
  resource: &str,
) -> Result<ResourceReader, ApplicationError> {
  use tokio::io::{AsyncReadExt, AsyncSeekExt};
  require_owner(app, owner).await?;
  if !resources::is_resource_id(resource) {
    return Err(ApplicationError::not_found());
  }
  let management = app.management.clone();
  let owner_id = owner.to_owned();
  let resource_id = resource.to_owned();
  let record = blocking(move || Ok(management.get_resource(&owner_id, &resource_id)?))
    .await?
    .ok_or_else(ApplicationError::not_found)?;
  if record.kind == ResourceKind::Website {
    let url = record.url.unwrap_or_default();
    let payload =
      format!("{}00000000-0000-0000-0000-000000000000\n{url}", resources::WEBSITE_PREFIX)
        .into_bytes();
    let length = payload.len() as u64;
    let version = format!("\"{resource}-{length}-{}\"", record.modified_at);
    return Ok(ResourceReader {
      path: std::path::PathBuf::new(),
      content: ResourceContent::Bytes(payload),
      length,
      mime_type: resources::WEBSITE_MIME.into(),
      version,
    });
  }
  let path =
    resources::linked::resolve(&app.management, owner, &app.data_dir.resources(owner), resource)
      .await?;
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
  let version = format!("\"{resource}-{length}-{modified}\"");
  let mime_type =
    if super::elicit::linked_id(&app.data_dir.resources(owner), &path, resource).is_some() {
      super::elicit::MIME.into()
    } else if record.kind == ResourceKind::Link {
      let mut prefix = [0; 512];
      let count = file.read(&mut prefix).await.map_err(ApplicationError::internal)?;
      file.rewind().await.map_err(ApplicationError::internal)?;
      resources::sniff_mime_type(&prefix[..count]).into()
    } else {
      record.mime_type
    };
  Ok(ResourceReader { content: ResourceContent::File(file), length, mime_type, version, path })
}
pub async fn metadata(
  app: &Arc<App>,
  owner: &str,
  resource: &str,
) -> Result<ResourceMetadata, ApplicationError> {
  let item = open(app, owner, resource).await?;
  let id = resource.to_owned();
  let (library, folder) = with_library(app, owner, move |management, owner, _| {
    Ok(resources::library::item(management, owner, &id)?)
  })
  .await?;
  Ok(ResourceMetadata {
    elicit_id: super::elicit::linked_id(&app.data_dir.resources(owner), &item.path, resource),
    id: resource.into(),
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
) -> Result<Resource, ApplicationError>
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
