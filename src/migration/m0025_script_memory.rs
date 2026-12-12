//! 24 to 25: move only the exact shared notes grant into its own six-bit mask.
//! The catalog owns session permissions. History and archived files are not grants.
use super::Data;
use serde_json::{Value, json};
use std::path::Path;

pub const SUMMARY: &str = "give script memory its own permissions outside the directory allowlist";

fn promote(permissions: &mut Value, memory: &Path, defaults: bool) -> Result<bool, String> {
  let Some(fields) = permissions.as_object_mut() else { return Ok(false) };
  let mut grant = None;
  if let Some(dirs) = fields.get_mut("directories").and_then(Value::as_array_mut) {
    let mut i = 0;
    while i < dirs.len() {
      if dirs[i]["path"].as_str().map(Path::new) != Some(memory) {
        i += 1;
        continue;
      }
      if grant.is_some() || !dirs[i]["permissions"].as_u64().is_some_and(|v| v <= 63) {
        return Err("invalid shared memory grant".into());
      }
      grant = Some(dirs.remove(i)["permissions"].take());
    }
  }
  // A retry after a partial commit must never widen a previously set mask.
  if fields.contains_key("memory") {
    return Ok(grant.is_some());
  }
  if let Some(mask) = grant {
    fields.insert("memory".into(), mask);
  } else if defaults {
    fields.insert("memory".into(), json!(63));
  } else {
    return Ok(false);
  }
  Ok(true)
}

pub fn apply(data: &mut Data<'_>) -> Result<(), String> {
  let memory = data.data_dir.canonicalize().map_err(|e| e.to_string())?.join("memory");
  if let Some(p) = data.config.pointer_mut("/defaults/tools/script_permissions") {
    promote(p, &memory, true)?;
  }
  let Some(db) = data.management else { return Ok(()) };
  let failed = |error: rusqlite::Error| error.to_string();
  if !db.table_exists(None, "sessions").map_err(failed)? {
    return Ok(());
  }
  let records = db.prepare(
    "SELECT id, record FROM sessions WHERE json_array_length(record, '$.session.tools.script_permissions.directories') > 0",
  ).and_then(|mut query| {
    query.query_map([], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)))?
      .collect::<Result<Vec<_>, _>>()
  }).map_err(failed)?;
  for (id, record) in records {
    let mut value: Value = serde_json::from_str(&record).map_err(|e| e.to_string())?;
    if let Some(p) = value.pointer_mut("/session/tools/script_permissions")
      && promote(p, &memory, false)?
    {
      db.execute("UPDATE sessions SET record=?1 WHERE id=?2", [value.to_string(), id])
        .map_err(failed)?;
    }
  }
  Ok(())
}
