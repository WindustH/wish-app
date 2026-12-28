//! Live website resources store an address on the development host, never a copy of its pages.
//! HTML files can also be served on an isolated preview origin with static sibling assets.
use super::{
  app::App,
  attachments,
  error::{ApplicationError, blocking},
};
use crate::storage::{
  management::{ManagementStore, resources::ResourceKind},
  resources,
};
use reqwest::Url;
use serde::Deserialize;
use std::{
  collections::HashMap,
  path::{Component, Path, PathBuf},
  sync::{Arc, Mutex},
  time::{Duration, Instant},
};
use tokio::io::{AsyncReadExt, AsyncSeekExt};
use tokio_util::sync::CancellationToken;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Website {
  pub url: String,
  pub name: Option<String>,
  pub parent: Option<String>,
}

fn address(raw: &str) -> Result<Url, ApplicationError> {
  let url = Url::parse(raw.trim()).map_err(|_| {
    ApplicationError::invalid("Enter a local HTTP or HTTPS URL").with_code("website.url_invalid")
  })?;
  let local = match url.host() {
    Some(url::Host::Domain(host)) => host.eq_ignore_ascii_case("localhost"),
    Some(url::Host::Ipv4(ip)) => ip.is_loopback(),
    Some(url::Host::Ipv6(ip)) => ip.is_loopback(),
    None => false,
  };
  if !local
    || !matches!(url.scheme(), "http" | "https")
    || !url.username().is_empty()
    || url.password().is_some()
    || raw.len() > 8192
  {
    return Err(
      ApplicationError::invalid("Use an HTTP(S) URL on localhost or a loopback address")
        .with_code("website.local_address_required"),
    );
  }
  Ok(url)
}

pub async fn create(
  app: &Arc<App>,
  owner: &str,
  input: Website,
) -> Result<resources::Resource, ApplicationError> {
  let url = address(&input.url)?;
  let name = resources::library::display_name(
    input
      .name
      .as_deref()
      .map(str::trim)
      .filter(|s| !s.is_empty())
      .unwrap_or(&url[url::Position::BeforeHost..url::Position::AfterPort]),
  )?;
  attachments::require_owner(app, owner).await?;
  let slot = app.get_session(owner).await?;
  let owner_id = owner.to_owned();
  let guard = slot.resource_publication.clone().read_owned().await;
  blocking(move || {
    let _guard = guard;
    slot.require_live()?;
    let resource =
      resources::save_website(&slot.management, &owner_id, url.as_str(), name, input.parent)?;
    if let Err(error) = slot.aliases.resource(&resource.id) {
      let _ =
        resources::library::delete(&slot.management, &owner_id, &slot.resource_dir, &resource.id);
      return Err(error);
    }
    Ok(resource)
  })
  .await
}

pub enum PreviewTarget {
  Upstream { url: Url, management: Arc<ManagementStore>, owner: String, resource_id: String },
  StaticDir { root: PathBuf, entry: PathBuf, entry_path: String },
  StaticResource { file: PathBuf },
}

pub(crate) struct StaticFile {
  pub file: tokio::fs::File,
  pub length: u64,
  pub version: String,
  pub mime_type: String,
}

pub(crate) enum StaticError {
  NotFound,
  Internal,
}

impl PreviewTarget {
  pub fn kind(&self) -> &'static str {
    match self {
      Self::Upstream { .. } => "upstream",
      Self::StaticDir { .. } => "static_dir",
      Self::StaticResource { .. } => "static_resource",
    }
  }

  pub fn site_path(&self) -> &str {
    match self {
      Self::Upstream { url, .. } => &url[url::Position::BeforePath..],
      Self::StaticDir { entry_path, .. } => entry_path.as_str(),
      Self::StaticResource { .. } => "/",
    }
  }

  pub async fn available(&self) -> bool {
    match self {
      Self::Upstream { management, owner, resource_id, .. } => {
        let management = management.clone();
        let owner = owner.clone();
        let resource_id = resource_id.clone();
        blocking(move || Ok(management.resource_exists(&owner, &resource_id)?))
          .await
          .unwrap_or(false)
      }
      Self::StaticDir { entry, .. } => tokio::fs::try_exists(entry).await.unwrap_or(false),
      Self::StaticResource { file } => tokio::fs::try_exists(file).await.unwrap_or(false),
    }
  }

  pub(crate) async fn open_static(&self, raw_path: &str) -> Result<StaticFile, StaticError> {
    match self {
      Self::Upstream { .. } => Err(StaticError::NotFound),
      Self::StaticResource { file } => {
        if raw_path != "/" {
          return Err(StaticError::NotFound);
        }
        open_regular_file(file, Some("text/html;charset=utf-8")).await
      }
      Self::StaticDir { root, entry, .. } => {
        let trimmed = raw_path.strip_prefix('/').unwrap_or(raw_path);
        let candidate = if trimmed.is_empty() {
          let index = root.join("index.html");
          match resolve_under_root(root, &index).await {
            Ok(path) => path,
            Err(_) => resolve_under_root(root, entry).await?,
          }
        } else {
          let decoded = percent_decode_utf8(trimmed).ok_or(StaticError::NotFound)?;
          if decoded.contains('\0') || decoded.contains('\\') {
            return Err(StaticError::NotFound);
          }
          let trailing_slash = decoded.ends_with('/');
          let rel = decoded.strip_suffix('/').unwrap_or(&decoded);
          let mut path = root.clone();
          for segment in rel.split('/') {
            if segment.is_empty() || segment.starts_with('.') {
              return Err(StaticError::NotFound);
            }
            path.push(segment);
          }
          if trailing_slash {
            path.push("index.html");
          }
          resolve_under_root(root, &path).await?
        };
        open_regular_file(&candidate, None).await
      }
    }
  }
}

async fn resolve_under_root(root: &Path, candidate: &Path) -> Result<PathBuf, StaticError> {
  let canonical = tokio::fs::canonicalize(candidate).await.map_err(|_| StaticError::NotFound)?;
  let relative = canonical.strip_prefix(root).map_err(|_| StaticError::NotFound)?;
  if relative.as_os_str().is_empty() {
    return Err(StaticError::NotFound);
  }
  for component in relative.components() {
    match component {
      Component::Normal(part) => {
        if part.to_str().is_none_or(|s| s.is_empty() || s.starts_with('.')) {
          return Err(StaticError::NotFound);
        }
      }
      _ => return Err(StaticError::NotFound),
    }
  }
  Ok(canonical)
}

async fn open_regular_file(
  path: &Path,
  forced_mime: Option<&'static str>,
) -> Result<StaticFile, StaticError> {
  // Linked paths are canonical at registration. Do not follow a replacement
  // symlink in any component between grant validation and the actual open.
  #[cfg(target_os = "linux")]
  let mut file = {
    let path = path.to_owned();
    let opened = crate::utils::blocking::io(move || {
      use rustix::fs::{CWD, Mode, OFlags, ResolveFlags, openat2};
      openat2(
        CWD,
        path,
        OFlags::RDONLY | OFlags::CLOEXEC | OFlags::NONBLOCK,
        Mode::empty(),
        ResolveFlags::NO_SYMLINKS | ResolveFlags::NO_MAGICLINKS,
      )
    })
    .await
    .map_err(|_| StaticError::Internal)?
    .map_err(|_| StaticError::NotFound)?;
    tokio::fs::File::from_std(opened.into())
  };
  #[cfg(not(target_os = "linux"))]
  let mut file = {
    if tokio::fs::canonicalize(path).await.map_err(|_| StaticError::NotFound)? != path {
      return Err(StaticError::NotFound);
    }
    tokio::fs::File::open(path).await.map_err(|_| StaticError::NotFound)?
  };
  let metadata = file.metadata().await.map_err(|_| StaticError::Internal)?;
  if !metadata.is_file() {
    return Err(StaticError::NotFound);
  }
  let length = metadata.len();
  let modified = metadata
    .modified()
    .ok()
    .and_then(|at| at.duration_since(std::time::UNIX_EPOCH).ok())
    .map(|at| at.as_nanos())
    .unwrap_or(0);
  let mime_type = if let Some(mime) = forced_mime {
    mime.to_owned()
  } else if let Some(mime) = static_mime_for_path(path) {
    mime.to_owned()
  } else {
    let mut prefix = [0u8; 512];
    let count = file.read(&mut prefix).await.map_err(|_| StaticError::Internal)?;
    file.rewind().await.map_err(|_| StaticError::Internal)?;
    resources::sniff_mime_type(&prefix[..count]).to_owned()
  };
  let version = format!("\"st-{length}-{modified}\"");
  Ok(StaticFile { file, length, version, mime_type })
}

fn static_mime_for_path(path: &Path) -> Option<&'static str> {
  let ext = path.extension()?.to_str()?.to_ascii_lowercase();
  Some(match ext.as_str() {
    "html" | "htm" => "text/html;charset=utf-8",
    "js" | "mjs" | "cjs" => "text/javascript;charset=utf-8",
    "css" => "text/css;charset=utf-8",
    "json" | "map" => "application/json;charset=utf-8",
    "wasm" => "application/wasm",
    "svg" => "image/svg+xml",
    "png" => "image/png",
    "jpg" | "jpeg" => "image/jpeg",
    "webp" => "image/webp",
    "gif" => "image/gif",
    "avif" => "image/avif",
    "ico" => "image/x-icon",
    "bmp" => "image/bmp",
    "woff" => "font/woff",
    "woff2" => "font/woff2",
    "ttf" => "font/ttf",
    "otf" => "font/otf",
    "mp4" | "m4v" => "video/mp4",
    "webm" => "video/webm",
    "ogv" => "video/ogg",
    "mp3" => "audio/mpeg",
    "ogg" | "oga" => "audio/ogg",
    "wav" => "audio/wav",
    "m4a" => "audio/mp4",
    "flac" => "audio/flac",
    "glb" => "model/gltf-binary",
    "gltf" => "model/gltf+json",
    "xml" => "application/xml;charset=utf-8",
    "xhtml" => "application/xhtml+xml;charset=utf-8",
    "txt" | "md" | "glsl" | "vert" | "frag" | "wgsl" | "obj" | "mtl" => "text/plain;charset=utf-8",
    "csv" => "text/csv;charset=utf-8",
    "vtt" => "text/vtt;charset=utf-8",
    "pdf" => "application/pdf",
    "bin" => "application/octet-stream",
    _ => return None,
  })
}

fn is_html_extension(name: &str) -> bool {
  Path::new(name)
    .extension()
    .and_then(|ext| ext.to_str())
    .is_some_and(|ext| ext.eq_ignore_ascii_case("html") || ext.eq_ignore_ascii_case("htm"))
}

fn percent_encode_segment(segment: &str) -> String {
  let mut out = String::with_capacity(segment.len());
  for byte in segment.bytes() {
    if byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_' | b'.' | b'~') {
      out.push(byte as char);
    } else {
      out.push_str(&format!("%{byte:02X}"));
    }
  }
  out
}

fn percent_decode_utf8(input: &str) -> Option<String> {
  let bytes = input.as_bytes();
  let mut out = Vec::with_capacity(bytes.len());
  let mut i = 0;
  while i < bytes.len() {
    if bytes[i] == b'%' {
      if i + 2 >= bytes.len() {
        return None;
      }
      let hi = (bytes[i + 1] as char).to_digit(16)?;
      let lo = (bytes[i + 2] as char).to_digit(16)?;
      out.push(((hi << 4) | lo) as u8);
      i += 3;
    } else {
      out.push(bytes[i]);
      i += 1;
    }
  }
  String::from_utf8(out).ok()
}

pub async fn read(
  app: &Arc<App>,
  owner: &str,
  id: &str,
) -> Result<PreviewTarget, ApplicationError> {
  attachments::require_owner(app, owner).await?;
  if !resources::is_resource_id(id) {
    return Err(ApplicationError::not_found());
  }
  let management = app.management.clone();
  let owner_id = owner.to_owned();
  let resource_id = id.to_owned();
  let record = blocking(move || Ok(management.get_resource(&owner_id, &resource_id)?))
    .await?
    .ok_or_else(ApplicationError::not_found)?;
  if record.kind == ResourceKind::Website {
    let raw =
      record.url.as_deref().ok_or_else(|| ApplicationError::invalid("Invalid website resource"))?;
    return Ok(PreviewTarget::Upstream {
      url: address(raw)?,
      management: app.management.clone(),
      owner: owner.to_owned(),
      resource_id: id.to_owned(),
    });
  }
  let source = attachments::open(app, owner, id).await?;
  let linked = record.kind == ResourceKind::Link;
  let is_html = if source.mime_type == "text/html" {
    true
  } else if matches!(
    source.mime_type.as_str(),
    "text/plain" | "application/xml" | "application/xhtml+xml"
  ) {
    let linked_html = linked
      && source.path.file_name().and_then(|name| name.to_str()).is_some_and(is_html_extension);
    if linked_html {
      true
    } else {
      record.display_name.or(record.name).as_deref().is_some_and(is_html_extension)
    }
  } else {
    false
  };
  if !is_html {
    return Err(ApplicationError::invalid("Not a website or HTML resource"));
  }
  if linked {
    let canonical =
      tokio::fs::canonicalize(&source.path).await.map_err(|_| ApplicationError::not_found())?;
    if canonical != source.path {
      return Err(ApplicationError::not_found());
    }
    let root = canonical
      .parent()
      .ok_or_else(|| ApplicationError::invalid("Invalid HTML file path"))?
      .to_path_buf();
    let entry_path = format!(
      "/{}",
      percent_encode_segment(
        canonical
          .file_name()
          .and_then(|name| name.to_str())
          .filter(|name| !name.is_empty() && !name.starts_with('.'))
          .ok_or_else(|| ApplicationError::invalid("Invalid HTML file name"))?,
      )
    );
    return Ok(PreviewTarget::StaticDir { root, entry: canonical, entry_path });
  }
  Ok(PreviewTarget::StaticResource { file: source.path })
}

pub(crate) struct Preview {
  pub source: PreviewTarget,
  /// Optional client asset, scoped to this temporary preview origin. Never persisted.
  pub client_script: String,
  pub secret: String,
  owner: String,
  resource: String,
  stop: CancellationToken,
  expires: Instant,
  pub secure_cookies: std::sync::atomic::AtomicBool,
}

impl Preview {
  pub async fn closed(&self) {
    tokio::select! {
      _ = self.stop.cancelled() => {},
      _ = tokio::time::sleep_until(self.expires.into()) => {},
    }
  }
}

#[derive(Default)]
pub(crate) struct Previews(Mutex<HashMap<String, Arc<Preview>>>);
impl Previews {
  fn grants(&self) -> std::sync::MutexGuard<'_, HashMap<String, Arc<Preview>>> {
    self.0.lock().unwrap_or_else(std::sync::PoisonError::into_inner)
  }
  pub async fn issue(
    app: &Arc<App>,
    owner: String,
    resource: String,
    client_script: String,
  ) -> Result<(String, String, &'static str), ApplicationError> {
    app.lifecycle.require_open()?;
    let slot = app.get_session(&owner).await?;
    let _publication = slot.resource_publication.read().await;
    slot.require_live()?;
    let source = read(app, &owner, &resource).await?;
    let kind = source.kind();
    let label = format!("ws-{}", uuid::Uuid::new_v4().simple());
    let secret = uuid::Uuid::new_v4().simple().to_string();
    app
      .lifecycle
      .while_open(|| {
        let mut grants = app.previews.grants();
        if grants.len() >= 512 {
          return Err(
            ApplicationError::conflict("Too many active website previews")
              .with_code("website.preview_limit"),
          );
        }
        grants.insert(
          label.clone(),
          Arc::new(Preview {
            source,
            client_script,
            secret: secret.clone(),
            owner,
            resource,
            stop: app.lifecycle.stop.child_token(),
            secure_cookies: false.into(),
            expires: Instant::now() + Duration::from_secs(3600),
          }),
        );
        Ok((label, secret, kind))
      })
      .ok_or_else(ApplicationError::shutting_down)?
  }
  pub(crate) fn get(&self, label: &str) -> Option<Arc<Preview>> {
    self
      .grants()
      .get(label)
      .filter(|g| g.expires > Instant::now() && !g.stop.is_cancelled())
      .cloned()
  }
  pub(crate) fn close(&self, owner: &str, resource: &str, label: &str) {
    let mut grants = self.grants();
    if grants.get(label).is_some_and(|g| g.owner == owner && g.resource == resource)
      && let Some(grant) = grants.remove(label)
    {
      grant.stop.cancel();
    }
  }
  pub(super) fn revoke(&self, owner: &str, resource: Option<&str>) {
    self.grants().retain(|_, grant| {
      if grant.owner == owner && resource.is_none_or(|id| id == grant.resource) {
        grant.stop.cancel();
        false
      } else {
        true
      }
    });
  }
  pub(crate) fn discard(&self, label: &str) {
    if let Some(grant) = self.grants().remove(label) {
      grant.stop.cancel();
    }
  }
  pub(super) async fn reap(&self) {
    let entries = self.grants().clone();
    for (label, grant) in entries {
      if grant.expires <= Instant::now() || !grant.source.available().await {
        self.discard(&label);
      }
    }
  }
}
