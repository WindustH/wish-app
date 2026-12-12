//! A private, persistent project directory, distinct from shell logs and temporary files.
use super::error::ApplicationError as Error;
use crate::storage::data_dir::DataDir;
use std::{
  fs,
  io::ErrorKind,
  path::{Path, PathBuf},
};

pub fn auto(path: &Path) -> bool {
  path.as_os_str() == "auto"
}

pub(super) fn directory(path: &Path, reuse: bool) -> Result<(), Error> {
  if reuse {
    match fs::symlink_metadata(path) {
      Ok(meta) if meta.is_dir() => return Ok(()),
      Err(e) if e.kind() == ErrorKind::NotFound => {}
      Ok(_) => return Err(Error::conflict(format!("{} is not a directory", path.display()))),
      Err(e) => return Err(Error::internal(e)),
    }
  }
  let mut builder = fs::DirBuilder::new();
  #[cfg(unix)]
  {
    use std::os::unix::fs::DirBuilderExt;
    builder.mode(0o700);
  }
  match builder.create(path) {
    Ok(()) => Ok(()),
    Err(e) if e.kind() == ErrorKind::AlreadyExists => {
      if reuse && fs::symlink_metadata(path).map_err(Error::internal)?.is_dir() {
        Ok(())
      } else {
        Err(Error::conflict(format!("{} occupied or not a private directory", path.display())))
      }
    }
    Err(e) => Err(Error::internal(e)),
  }
}

/// Only an existing owner can reopen an existing workspace, never a new session with a supplied ID.
pub fn ensure(data: &DataDir, id: &str, reuse: bool) -> Result<PathBuf, Error> {
  let owner = uuid::Uuid::parse_str(id).map_err(|_| Error::invalid("invalid workspace owner"))?;
  if owner.to_string() != id {
    return Err(Error::invalid("invalid workspace owner"));
  }
  directory(&data.workspace_root(), true)?;
  let path = data.workspace(id);
  directory(&path, reuse)?;
  Ok(path)
}

/// Never follow a substituted workspace root during archiving, cleanup or recovery.
pub fn check_root(data: &DataDir) -> Result<(), Error> {
  match fs::symlink_metadata(data.workspace_root()) {
    Ok(meta) if meta.is_dir() => Ok(()),
    Err(e) if e.kind() == ErrorKind::NotFound => Ok(()),
    Ok(_) => Err(Error::conflict("workspace root is not a directory")),
    Err(e) => Err(Error::internal(e)),
  }
}
