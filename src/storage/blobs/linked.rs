//! Explicit references to local files. Stored purely in SQLite; the source is never copied.
use super::*;
use crate::storage::management::{ManagementStore, blobs::BlobKind};
use tokio::io::AsyncReadExt;

pub async fn describe(id: &str, path: &str) -> Result<Blob, RepositoryError> {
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
  Ok(Blob {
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
) -> Result<Blob, RepositoryError> {
  if !Path::new(path).is_absolute() {
    return Err(RepositoryError::invalid("local file path must be absolute"));
  }
  let path = tokio::fs::canonicalize(path).await.map_err(|_| RepositoryError::not_found())?;
  let path =
    path.to_str().ok_or_else(|| RepositoryError::invalid("file path must be valid UTF-8"))?;
  let id = id_for_path(path);
  let mut blob = describe(&id, path).await?;
  if let Some(record) = management.get_blob(owner, &id)?
    && record.mime_type == super::ELICIT_MIME
    && record.source_path.as_deref() == Some(path)
  {
    blob.mime_type = record.mime_type;
  }
  management.upsert_link_blob(owner, &id, path, &blob.mime_type, blob.byte_count as u64)?;
  Ok(blob)
}

pub(crate) fn id_for_path(canonical: &str) -> String {
  blob_id(format!("wish-local-file\0{canonical}").as_bytes())
}

/// Ordinary blob paths retain their directory boundary; registered references opt in to external paths.
pub async fn resolve(
  management: &ManagementStore,
  owner: &str,
  directory: &Path,
  id: &str,
) -> Result<PathBuf, RepositoryError> {
  if !is_blob_id(id) {
    return Err(RepositoryError::not_found());
  }
  let record = management.get_blob(owner, id)?.ok_or_else(RepositoryError::not_found)?;
  match record.kind {
    BlobKind::File => {
      let path = directory.join(id);
      if !tokio::fs::try_exists(&path).await.map_err(RepositoryError::internal)? {
        return Err(RepositoryError::not_found());
      }
      let root = tokio::fs::canonicalize(directory).await.map_err(RepositoryError::internal)?;
      let canonical = tokio::fs::canonicalize(path).await.map_err(RepositoryError::internal)?;
      if canonical.parent() != Some(root.as_path()) {
        return Err(RepositoryError::invalid("blob escapes its directory"));
      }
      Ok(canonical)
    }
    BlobKind::Link => {
      let path = record.source_path.ok_or_else(RepositoryError::not_found)?;
      Ok(PathBuf::from(path))
    }
    BlobKind::Website => Err(RepositoryError::not_found()),
  }
}
