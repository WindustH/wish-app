//! Explicit references to local files. Stored purely in SQLite; the source is never copied.
use super::*;
use crate::storage::management::{ManagementStore, resources::ResourceKind};
use tokio::io::AsyncReadExt;

pub async fn describe(id: &str, path: &str) -> Result<Resource, RepositoryError> {
  let metadata = tokio::fs::metadata(path).await.map_err(|_| RepositoryError::not_found())?;
  if metadata.is_dir() {
    return Err(RepositoryError::LinkedPathIsDirectory);
  }
  if !metadata.is_file() {
    return Err(RepositoryError::invalid("linked path must be a regular file"));
  }
  let mut file = tokio::fs::File::open(path).await.map_err(RepositoryError::internal)?;
  let mut prefix = [0; 512];
  let length = file.read(&mut prefix).await.map_err(RepositoryError::internal)?;
  Ok(Resource {
    id: id.into(),
    path: path.into(),
    linked: true,
    mime_type: sniff_mime_type(&prefix[..length]).into(),
    byte_count: usize::try_from(metadata.len()).map_err(RepositoryError::internal)?,
    url: None,
  })
}

pub async fn register(
  management: &ManagementStore,
  owner: &str,
  path: &str,
) -> Result<Resource, RepositoryError> {
  if !Path::new(path).is_absolute() {
    return Err(RepositoryError::invalid("local file path must be absolute"));
  }
  let path = tokio::fs::canonicalize(path).await.map_err(|_| RepositoryError::not_found())?;
  let path =
    path.to_str().ok_or_else(|| RepositoryError::invalid("file path must be valid UTF-8"))?;
  let id = id_for_path(path);
  let mut resource = describe(&id, path).await?;
  crate::utils::blocking_section(|| {
    if let Some(record) = management.get_resource(owner, &id)?
      && record.mime_type == super::ELICIT_MIME
      && record.source_path.as_deref() == Some(path)
    {
      resource.mime_type = record.mime_type;
    }
    management.upsert_link_resource(
      owner,
      &id,
      path,
      &resource.mime_type,
      resource.byte_count as u64,
    )?;
    Ok(resource)
  })
}

pub(crate) fn id_for_path(canonical: &str) -> String {
  resource_id(format!("wish-local-file\0{canonical}").as_bytes())
}

/// Ordinary resource paths retain their directory boundary; registered references opt in to external paths.
pub async fn resolve(
  management: &ManagementStore,
  owner: &str,
  directory: &Path,
  id: &str,
) -> Result<PathBuf, RepositoryError> {
  if !is_resource_id(id) {
    return Err(RepositoryError::not_found());
  }
  let record = crate::utils::blocking_section(|| management.get_resource(owner, id))?
    .ok_or_else(RepositoryError::not_found)?;
  match record.kind {
    ResourceKind::File => {
      let path = directory.join(id);
      if !tokio::fs::try_exists(&path).await.map_err(RepositoryError::internal)? {
        return Err(RepositoryError::not_found());
      }
      let root = tokio::fs::canonicalize(directory).await.map_err(RepositoryError::internal)?;
      let canonical = tokio::fs::canonicalize(path).await.map_err(RepositoryError::internal)?;
      if canonical.parent() != Some(root.as_path()) {
        return Err(RepositoryError::invalid("resource escapes its directory"));
      }
      Ok(canonical)
    }
    ResourceKind::Link => {
      let path = record.source_path.ok_or_else(RepositoryError::not_found)?;
      Ok(PathBuf::from(path))
    }
    ResourceKind::Website => Err(RepositoryError::not_found()),
  }
}
