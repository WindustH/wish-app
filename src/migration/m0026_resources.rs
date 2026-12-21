//! Resource links, archives and both SQLite databases must change together. A
//! normal startup must not upgrade just the databases on a pre-cutover host.
use super::Data;
use std::path::Path;
pub const SUMMARY: &str = "replace the blob protocol with library and resource identities";
pub fn require_offline_cutover(dir: &Path, config: &serde_json::Value) -> Result<(), String> {
  if ["management.sqlite", "wish.sqlite", "blobs", "archives"].iter().any(|p| dir.join(p).exists())
    || config.pointer("/defaults/tools/blob").is_some()
    || config.pointer("/defaults/tools/blob_delivery").is_some()
    || config.pointer("/defaults/tools/script_permissions/blobs").is_some()
  {
    return Err("resource cutover required: upgrade to format 25 first, stop Wish, then run tools/migrate_resources.py on an offline copy".into());
  }
  Ok(())
}
pub fn apply(_: &mut Data<'_>) -> Result<(), String> {
  Ok(())
}
