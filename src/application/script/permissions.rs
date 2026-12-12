//! Stable six-bit masks, in display order. Managed objects and task logs cannot be
//! mutated as ordinary files, even by a client constructing its own settings patch.
use serde::{Deserialize, Serialize};
pub const LIST: u8 = 1;
pub const SEARCH: u8 = 2;
pub const READ: u8 = 4;
pub const CREATE: u8 = 8;
pub const MODIFY: u8 = 16;
pub const DELETE: u8 = 32;
const RO: u8 = LIST | SEARCH | READ;
const RW: u8 = RO | CREATE | MODIFY | DELETE;
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Mount {
  pub path: std::path::PathBuf,
  pub permissions: u8,
}
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields, try_from = "Wire")]
pub struct Permissions {
  pub blobs: u8,
  pub shell: u8,
  pub workspace: u8,
  pub memory: u8,
  // Independent of the default-on shell switches. Old grants authorize neither.
  pub mcp: bool,
  pub skills: bool,
  pub directories: Vec<Mount>,
}
impl Default for Permissions {
  fn default() -> Self {
    Self {
      blobs: RO,
      shell: RO,
      workspace: RW,
      memory: 0,
      mcp: false,
      skills: false,
      directories: vec![],
    }
  }
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Wire {
  blobs: u8,
  shell: u8,
  workspace: u8,
  #[serde(default)]
  memory: u8,
  #[serde(default)]
  mcp: bool,
  #[serde(default)]
  skills: bool,
  #[serde(default)]
  directories: Vec<Mount>,
}
impl TryFrom<Wire> for Permissions {
  type Error = &'static str;
  fn try_from(w: Wire) -> Result<Self, Self::Error> {
    if w.blobs > RO || w.shell > RO || w.workspace > RW || w.memory > RW || w.directories.len() > 32
    {
      return Err("invalid script permissions");
    }
    for (i, m) in w.directories.iter().enumerate() {
      if m.permissions > RW
        || !m.path.is_absolute()
        || m.path.parent().is_none()
        || m.path.as_os_str().len() > 4096
        || m.path.components().any(|c| matches!(c, std::path::Component::ParentDir))
        || w.directories[..i]
          .iter()
          .any(|v| v.path.starts_with(&m.path) || m.path.starts_with(&v.path))
      {
        return Err("script directories must be absolute, non-overlapping, non-root paths");
      }
    }
    Ok(Self {
      blobs: w.blobs,
      shell: w.shell,
      workspace: w.workspace,
      memory: w.memory,
      mcp: w.mcp,
      skills: w.skills,
      directories: w.directories,
    })
  }
}
impl Permissions {
  /// Existing session descriptors without an explicit grant keep no shared
  /// access. Only the global defaults for newly created sessions start writable.
  pub(crate) fn global_defaults() -> Self {
    Self { memory: RW, ..Self::default() }
  }
  /// Validate newly granted paths at the operator boundary. The runtime still
  /// has to enforce this policy on every mount (paths can disappear or move).
  pub(crate) async fn validate_new(
    &self,
    previous: &Self,
    data: &std::path::Path,
    config: &std::path::Path,
  ) -> Result<(), crate::application::error::ApplicationError> {
    use crate::application::error::ApplicationError as Error;
    if self.directories == previous.directories {
      return Ok(());
    }
    let data = tokio::fs::canonicalize(data).await.map_err(Error::internal)?;
    let config = tokio::fs::canonicalize(config).await.map_err(Error::internal)?;
    for grant in &self.directories {
      if previous.directories.contains(grant) {
        continue;
      }
      let path = &grant.path;
      if reserved(path, &data, &config)
        || tokio::fs::canonicalize(path).await.as_ref().ok() != Some(path)
        || !tokio::fs::metadata(path).await.is_ok_and(|v| v.is_dir())
      {
        return Err(Error::invalid(format!(
          "script directory must be an existing non-symlink directory outside Wish data, configuration and system paths: {}",
          path.display()
        )));
      }
    }
    Ok(())
  }
}
pub(super) fn reserved(
  path: &std::path::Path,
  data: &std::path::Path,
  config: &std::path::Path,
) -> bool {
  path.starts_with(data) || data.starts_with(path) || protected(path, config)
}
pub(super) fn protected(path: &std::path::Path, config: &std::path::Path) -> bool {
  use std::path::Path;
  [config, Path::new("/proc"), Path::new("/sys"), Path::new("/dev")]
    .iter()
    .any(|v| path.starts_with(v) || v.starts_with(path))
}
