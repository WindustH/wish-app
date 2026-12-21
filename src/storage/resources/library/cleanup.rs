//! Library reclamation backed by `management.sqlite`.
use super::RepositoryError;
use crate::storage::management::{ManagementStore, resources::ResourceKind};
use serde::Serialize;
use std::{collections::HashSet, path::Path};

#[derive(Default, Serialize)]
pub struct Cleanup {
  pub missing_links: u64,
  pub unused_hidden: u64,
  pub stale_entries: u64,
  pub bytes: u64,
  pub protected: u64,
  pub ids: Vec<String>,
}

pub struct CleanupOptions<'a> {
  pub missing_links: bool,
  pub unused_hidden: bool,
  /// The caller could not establish resource ownership; preserve every candidate.
  pub retain_all: bool,
  /// Restrict application to the reviewed set; eligibility is still checked again.
  pub ids: Option<&'a HashSet<String>>,
}

pub fn cleanup(
  management: &ManagementStore,
  owner: &str,
  directory: &Path,
  retained: &HashSet<String>,
  options: CleanupOptions<'_>,
  apply: bool,
) -> Result<Cleanup, RepositoryError> {
  cleanup_tracked(management, owner, directory, retained, options, apply, &mut false)
}

pub fn cleanup_tracked(
  management: &ManagementStore,
  owner: &str,
  directory: &Path,
  retained: &HashSet<String>,
  options: CleanupOptions<'_>,
  apply: bool,
  removed_file: &mut bool,
) -> Result<Cleanup, RepositoryError> {
  let mut rows = management.list_owner_resources(owner)?;
  rows.sort_by(|a, b| a.resource_id.cmp(&b.resource_id));
  let mut result = Cleanup::default();
  for row in rows {
    if options.ids.is_some_and(|ids| !ids.contains(&row.resource_id)) {
      continue;
    }
    let mut disk_file: Option<(std::path::PathBuf, u64)> = None;
    let mut missing_link = false;
    let mut stale = false;
    match row.kind {
      ResourceKind::File => {
        let path = directory.join(&row.resource_id);
        match std::fs::symlink_metadata(&path) {
          Ok(meta) if meta.is_file() => disk_file = Some((path, meta.len())),
          Ok(_) => continue,
          Err(error) if error.kind() == std::io::ErrorKind::NotFound => stale = true,
          Err(error) => return Err(RepositoryError::internal(error)),
        }
      }
      ResourceKind::Link => {
        if let Some(source) = &row.source_path {
          missing_link = match std::fs::metadata(source) {
            Ok(meta) => !meta.is_file(),
            Err(error)
              if matches!(
                error.kind(),
                std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
              ) =>
            {
              true
            }
            // An inaccessible source might return later. Do not label it a broken link.
            Err(_) => false,
          };
        } else {
          missing_link = true;
        }
      }
      ResourceKind::Website => {}
    }

    let broken = options.missing_links && missing_link;
    let hidden = options.unused_hidden && !row.visible;
    if !broken && !hidden {
      continue;
    }
    if options.retain_all || retained.contains(&row.resource_id) {
      result.protected += u64::from(!stale);
      continue;
    }
    if let Some((path, bytes)) = disk_file {
      result.bytes += bytes;
      if apply {
        match std::fs::remove_file(path) {
          Ok(()) => *removed_file = true,
          Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
          Err(error) => return Err(RepositoryError::internal(error)),
        }
      }
    }
    if stale {
      result.stale_entries += 1;
    } else if broken {
      result.missing_links += 1;
    } else {
      result.unused_hidden += 1;
    }
    result.ids.push(row.resource_id);
  }
  if apply && !result.ids.is_empty() {
    management.delete_resource_rows(owner, &result.ids)?;
  }
  Ok(result)
}

/// History pruning only offers resources released by history; visible membership wins
/// even if it was changed after that selection. Linked originals are never unlinked.
pub fn release_hidden(
  management: &ManagementStore,
  owner: &str,
  directory: &Path,
  ids: &HashSet<String>,
  apply: bool,
) -> Result<Cleanup, RepositoryError> {
  cleanup(
    management,
    owner,
    directory,
    &HashSet::new(),
    CleanupOptions { missing_links: false, unused_hidden: true, retain_all: false, ids: Some(ids) },
    apply,
  )
}
