//! Migrate per-session `.library.json`, `<sha256>.json` sidecars, and website pseudo-blob files
//! into `management.sqlite`. Real stored file bodies stay on disk at `blobs/<owner_id>/<sha256>`.
use super::Data;
use rusqlite::{Connection, OptionalExtension, params};
use serde::Deserialize;
use serde_json::Value;
use std::{
  collections::{BTreeMap, BTreeSet},
  fs,
  io::Read,
  path::Path,
  time::UNIX_EPOCH,
};

pub const SUMMARY: &str = "move blob, link, website, folder and bookmark metadata into SQLite";

const WEBSITE_PREFIX: &str = "Wish-Website/1\n";
const WEBSITE_MIME: &str = "application/vnd.wish.website";

const SCHEMA: &str = "
  CREATE TABLE IF NOT EXISTS blobs(
    owner_id TEXT NOT NULL,
    blob_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('file','link','website')),
    mime_type TEXT NOT NULL,
    byte_count INTEGER NOT NULL DEFAULT 0,
    source_path TEXT,
    url TEXT,
    visible INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0,
    name TEXT,
    display_name TEXT,
    folder_id TEXT,
    modified_at INTEGER NOT NULL DEFAULT 0,
    library_recorded INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(owner_id, blob_id)
  );
  CREATE INDEX IF NOT EXISTS blobs_owner_order ON blobs(owner_id, pinned DESC, modified_at DESC, blob_id DESC);
  CREATE INDEX IF NOT EXISTS blobs_owner_folder ON blobs(owner_id, folder_id);
  CREATE TABLE IF NOT EXISTS library_folders(
    owner_id TEXT NOT NULL,
    id TEXT NOT NULL,
    name TEXT NOT NULL,
    parent TEXT,
    linked_path TEXT,
    aliases TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(owner_id, id)
  );
  CREATE INDEX IF NOT EXISTS library_folders_owner_parent ON library_folders(owner_id, parent);
  CREATE TABLE IF NOT EXISTS library_bookmarks(
    owner_id TEXT NOT NULL,
    id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    block INTEGER,
    start_offset INTEGER,
    end_offset INTEGER,
    text TEXT NOT NULL,
    name TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY(owner_id, id)
  );
  CREATE INDEX IF NOT EXISTS library_bookmarks_owner_created ON library_bookmarks(owner_id, created_at DESC, id DESC);
  CREATE TABLE IF NOT EXISTS retired_blob_metadata_files(
    owner_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    PRIMARY KEY(owner_id, filename)
  );
";

#[derive(Deserialize)]
struct RawSidecar {
  id: String,
  mime_type: String,
  byte_count: usize,
  path: String,
  #[serde(default)]
  linked: bool,
}

#[derive(Default, Deserialize)]
struct RawLibraryEntry {
  #[serde(default)]
  visible: bool,
  #[serde(default)]
  pinned: bool,
  #[serde(default)]
  name: Option<String>,
  #[serde(default)]
  display_name: Option<String>,
}

#[derive(Deserialize)]
struct RawFolder {
  name: String,
  #[serde(default)]
  parent: Option<String>,
  #[serde(default)]
  linked_path: Option<String>,
  #[serde(default)]
  aliases: BTreeMap<String, String>,
}

#[derive(Deserialize)]
struct RawBookmark {
  seq: u64,
  #[serde(default)]
  block: Option<usize>,
  #[serde(default)]
  start: Option<usize>,
  #[serde(default)]
  end: Option<usize>,
  text: String,
  name: String,
  created_at: u64,
}

#[derive(Deserialize)]
struct RawLibrary {
  version: u8,
  #[serde(default)]
  entries: BTreeMap<String, RawLibraryEntry>,
  #[serde(default)]
  folders: BTreeMap<String, RawFolder>,
  #[serde(default)]
  locations: BTreeMap<String, String>,
  #[serde(default)]
  bookmarks: BTreeMap<String, RawBookmark>,
}

fn is_blob_id(id: &str) -> bool {
  id.len() == 64 && id.bytes().all(|b| b.is_ascii_hexdigit())
}

fn has_table(db: &Connection, name: &str) -> Result<bool, String> {
  db.query_row("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1", [name], |_| Ok(()))
    .optional()
    .map(|row| row.is_some())
    .map_err(|error| error.to_string())
}

fn modified_ms(metadata: &fs::Metadata) -> u64 {
  metadata
    .modified()
    .ok()
    .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
    .map(|d| d.as_millis().min(u64::MAX as u128) as u64)
    .unwrap_or(0)
}

fn sniff_mime(bytes: &[u8]) -> &'static str {
  if bytes.starts_with(b"\x89PNG\r\n\x1a\n") {
    return "image/png";
  }
  if bytes.starts_with(b"\xff\xd8\xff") {
    return "image/jpeg";
  }
  if bytes.starts_with(b"GIF87a") || bytes.starts_with(b"GIF89a") {
    return "image/gif";
  }
  if bytes.len() >= 12 && &bytes[..4] == b"RIFF" && &bytes[8..12] == b"WEBP" {
    return "image/webp";
  }
  if bytes.starts_with(b"BM") {
    return "image/bmp";
  }
  if bytes.starts_with(b"II*\x00") || bytes.starts_with(b"MM\x00*") {
    return "image/tiff";
  }
  if bytes.starts_with(b"%PDF-") {
    return "application/pdf";
  }
  if bytes.len() >= 12 && &bytes[4..8] == b"ftyp" {
    return "video/mp4";
  }
  if bytes.starts_with(b"\x1a\x45\xdf\xa3") {
    return "video/webm";
  }
  if bytes.starts_with(b"OggS") {
    return "audio/ogg";
  }
  if bytes.len() >= 12 && &bytes[..4] == b"RIFF" && &bytes[8..12] == b"WAVE" {
    return "audio/wav";
  }
  if bytes.starts_with(b"fLaC") {
    return "audio/flac";
  }
  if bytes.starts_with(b"ID3") || (bytes.len() >= 2 && bytes[0] == 0xff && (bytes[1] & 0xe0) == 0xe0)
  {
    return "audio/mpeg";
  }
  let text = std::str::from_utf8(bytes).or_else(|error| {
    if error.error_len().is_none() {
      std::str::from_utf8(&bytes[..error.valid_up_to()])
    } else {
      Err(error)
    }
  });
  if text
    .is_ok_and(|text| text.chars().all(|c| !c.is_control() || matches!(c, '\n' | '\r' | '\t')))
  {
    "text/plain"
  } else {
    "application/octet-stream"
  }
}

fn read_prefix(path: &Path) -> Result<(Vec<u8>, u64, u64), String> {
  let mut file = fs::File::open(path).map_err(|e| format!("open {}: {e}", path.display()))?;
  let meta = file.metadata().map_err(|e| format!("stat {}: {e}", path.display()))?;
  let len = meta.len();
  let modified = modified_ms(&meta);
  let mut buf = [0u8; 512];
  let n = file.read(&mut buf).map_err(|e| format!("read {}: {e}", path.display()))?;
  Ok((buf[..n].to_vec(), len, modified))
}

fn parse_website_url(path: &Path) -> Result<Option<String>, String> {
  let bytes = fs::read(path).map_err(|e| format!("read website {}: {e}", path.display()))?;
  if bytes.len() > 8300 {
    return Ok(None);
  }
  let Ok(text) = std::str::from_utf8(&bytes) else {
    return Ok(None);
  };
  let Some((key, raw)) = text.strip_prefix(WEBSITE_PREFIX).and_then(|s| s.split_once('\n')) else {
    return Ok(None);
  };
  if uuid::Uuid::parse_str(key).is_err() {
    return Ok(None);
  }
  let url = raw.trim();
  if url.is_empty() || url.len() > 8192 {
    return Ok(None);
  }
  Ok(Some(url.to_owned()))
}

pub fn apply(data: &mut Data) -> Result<(), String> {
  let Some(db) = data.management else {
    return Ok(());
  };
  db.execute_batch(SCHEMA).map_err(|e| e.to_string())?;
  let blobs_root = data.data_dir.join("blobs");
  let owners = match fs::read_dir(&blobs_root) {
    Ok(entries) => entries,
    Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
    Err(e) => return Err(format!("read {}: {e}", blobs_root.display())),
  };
  for entry in owners {
    let entry = entry.map_err(|e| e.to_string())?;
    if !entry.file_type().map_err(|e| e.to_string())?.is_dir() {
      continue;
    }
    let owner_id = entry.file_name().to_string_lossy().into_owned();
    if uuid::Uuid::parse_str(&owner_id).is_err() {
      continue;
    }
    migrate_owner(db, &owner_id, &entry.path())?;
  }
  Ok(())
}

fn migrate_owner(db: &Connection, owner_id: &str, dir: &Path) -> Result<(), String> {
  let library_path = dir.join(".library.json");
  let raw_library: Option<RawLibrary> = match fs::read(&library_path) {
    Ok(bytes) => {
      if bytes.len() > 16 * 1024 * 1024 {
        return Err(format!("oversized library file {}", library_path.display()));
      }
      let lib: RawLibrary = serde_json::from_slice(&bytes)
        .map_err(|e| format!("parse {}: {e}", library_path.display()))?;
      if lib.version != 1 {
        return Err(format!("unsupported library version {} in {}", lib.version, library_path.display()));
      }
      db.execute(
        "INSERT OR IGNORE INTO retired_blob_metadata_files(owner_id,filename) VALUES(?1,'.library.json')",
        [owner_id],
      )
      .map_err(|e| e.to_string())?;
      Some(lib)
    }
    Err(e) if e.kind() == std::io::ErrorKind::NotFound => None,
    Err(e) => return Err(format!("read {}: {e}", library_path.display())),
  };

  let mut valid_folders = BTreeSet::new();
  if let Some(lib) = &raw_library {
    for (folder_id, folder) in &lib.folders {
      let aliases = serde_json::to_string(&folder.aliases).map_err(|e| e.to_string())?;
      db.execute(
        "INSERT OR REPLACE INTO library_folders(owner_id,id,name,parent,linked_path,aliases)
         VALUES(?1,?2,?3,?4,?5,?6)",
        params![owner_id, folder_id, folder.name, folder.parent, folder.linked_path, aliases],
      )
      .map_err(|e| e.to_string())?;
      valid_folders.insert(folder_id.clone());
    }
    for (bookmark_id, bm) in &lib.bookmarks {
      db.execute(
        "INSERT OR REPLACE INTO library_bookmarks(owner_id,id,seq,block,start_offset,end_offset,text,name,created_at)
         VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9)",
        params![
          owner_id,
          bookmark_id,
          bm.seq as i64,
          bm.block.map(|v| v as i64),
          bm.start.map(|v| v as i64),
          bm.end.map(|v| v as i64),
          bm.text,
          bm.name,
          bm.created_at as i64,
        ],
      )
      .map_err(|e| e.to_string())?;
    }
  }

  let mut body_files: BTreeMap<String, (Vec<u8>, u64, u64)> = BTreeMap::new();
  let mut sidecars: BTreeMap<String, (RawSidecar, u64)> = BTreeMap::new();
  let entries = fs::read_dir(dir).map_err(|e| format!("read {}: {e}", dir.display()))?;
  for entry in entries {
    let entry = entry.map_err(|e| e.to_string())?;
    let ftype = entry.file_type().map_err(|e| e.to_string())?;
    if !ftype.is_file() {
      continue;
    }
    let name = entry.file_name().to_string_lossy().into_owned();
    if is_blob_id(&name) {
      let info = read_prefix(&entry.path())?;
      body_files.insert(name, info);
    } else if let Some(id) = name.strip_suffix(".json").filter(|id| is_blob_id(id)) {
      db.execute(
        "INSERT OR IGNORE INTO retired_blob_metadata_files(owner_id,filename) VALUES(?1,?2)",
        params![owner_id, name],
      )
      .map_err(|e| e.to_string())?;
      let meta = entry.metadata().map_err(|e| e.to_string())?;
      if meta.len() <= 64 * 1024
        && let Ok(bytes) = fs::read(entry.path())
        && let Ok(sidecar) = serde_json::from_slice::<RawSidecar>(&bytes)
        && sidecar.id == id
      {
        sidecars.insert(id.to_owned(), (sidecar, modified_ms(&meta)));
      }
    }
  }

  let mut all_ids: BTreeSet<String> = body_files.keys().cloned().collect();
  all_ids.extend(sidecars.keys().cloned());

  for id in all_ids {
    let lib_entry = raw_library.as_ref().and_then(|lib| lib.entries.get(&id));
    let folder_id = raw_library
      .as_ref()
      .and_then(|lib| lib.locations.get(&id))
      .filter(|fid| valid_folders.contains(*fid))
      .cloned();

    let (kind, mime_type, byte_count, source_path, url, modified_at, is_website) =
      match (body_files.get(&id), sidecars.get(&id)) {
        (Some((prefix, len, mtime)), Some((sidecar, _)))
          if !sidecar.linked
            && sidecar.mime_type == WEBSITE_MIME
            && prefix.starts_with(WEBSITE_PREFIX.as_bytes()) =>
        {
          if let Some(site_url) = parse_website_url(&dir.join(&id))? {
            (
              "website",
              WEBSITE_MIME.to_owned(),
              0u64,
              None,
              Some(site_url),
              *mtime,
              true,
            )
          } else {
            (
              "file",
              sniff_mime(prefix).to_owned(),
              *len,
              None,
              None,
              *mtime,
              false,
            )
          }
        }
        (Some((prefix, len, mtime)), Some((sidecar, _))) => {
          let mime = if sidecar.mime_type == WEBSITE_MIME {
            sniff_mime(prefix).to_owned()
          } else {
            sidecar.mime_type.clone()
          };
          ("file", mime, *len, None, None, *mtime, false)
        }
        (Some((prefix, len, mtime)), None) => {
          ("file", sniff_mime(prefix).to_owned(), *len, None, None, *mtime, false)
        }
        (None, Some((sidecar, mtime))) if sidecar.linked => (
          "link",
          sidecar.mime_type.clone(),
          sidecar.byte_count as u64,
          Some(sidecar.path.clone()),
          None,
          *mtime,
          false,
        ),
        (None, Some(_)) => {
          // Dangling non-linked sidecar without a body file; nothing real to preserve.
          continue;
        }
        (None, None) => continue,
      };

    let (visible, pinned, name, display_name, library_recorded) = match lib_entry {
      Some(entry) => (
        entry.visible,
        entry.pinned,
        entry.name.clone(),
        entry.display_name.clone(),
        true,
      ),
      None if raw_library.is_none() && kind == "link" => (true, false, None, None, true),
      None => (false, false, None, None, false),
    };

    db.execute(
      "INSERT OR REPLACE INTO blobs(owner_id,blob_id,kind,mime_type,byte_count,source_path,url,visible,pinned,name,display_name,folder_id,modified_at,library_recorded)
       VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14)",
      params![
        owner_id,
        id,
        kind,
        mime_type,
        byte_count as i64,
        source_path,
        url,
        i64::from(visible),
        i64::from(pinned),
        name,
        display_name,
        folder_id,
        modified_at as i64,
        i64::from(library_recorded),
      ],
    )
    .map_err(|e| e.to_string())?;

    if is_website {
      db.execute(
        "INSERT OR IGNORE INTO retired_blob_metadata_files(owner_id,filename) VALUES(?1,?2)",
        params![owner_id, id],
      )
      .map_err(|e| e.to_string())?;
    }
  }

  Ok(())
}

/// Remove retired `.library.json`, `<sha256>.json`, and website pseudo-blob files ONLY after the
/// SQLite migration transaction has committed. Safe to resume if interrupted mid-cleanup.
pub fn cleanup(directory: &Path) -> Result<(), String> {
  let database = directory.join("management.sqlite");
  if !database.is_file() {
    return Ok(());
  }
  let db = Connection::open(database).map_err(|e| e.to_string())?;
  if !has_table(&db, "retired_blob_metadata_files")? {
    return Ok(());
  }
  let items = db
    .prepare("SELECT owner_id, filename FROM retired_blob_metadata_files")
    .and_then(|mut query| {
      query
        .query_map([], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)))?
        .collect::<Result<Vec<_>, _>>()
    })
    .map_err(|e| e.to_string())?;

  for (owner_id, filename) in items {
    if uuid::Uuid::parse_str(&owner_id).is_err() {
      return Err(format!("invalid retired blob owner ID: {owner_id}"));
    }
    let allowed = filename == ".library.json"
      || filename.strip_suffix(".json").is_some_and(is_blob_id)
      || (is_blob_id(&filename)
        && db
          .query_row(
            "SELECT kind FROM blobs WHERE owner_id=?1 AND blob_id=?2",
            params![owner_id, filename],
            |r| r.get::<_, String>(0),
          )
          .optional()
          .map_err(|e| e.to_string())?
          .as_deref()
          == Some("website"));
    if !allowed {
      return Err(format!("refusing to remove non-retired file {owner_id}/{filename}"));
    }
    let path = directory.join("blobs").join(&owner_id).join(&filename);
    match fs::remove_file(&path) {
      Ok(()) => {}
      Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
      Err(e) => return Err(format!("remove retired blob metadata {}: {e}", path.display())),
    }
    db.execute(
      "DELETE FROM retired_blob_metadata_files WHERE owner_id=?1 AND filename=?2",
      params![owner_id, filename],
    )
    .map_err(|e| e.to_string())?;
  }
  db.execute_batch("DROP TABLE retired_blob_metadata_files").map_err(|e| e.to_string())?;
  // Silence unused Value import if needed
  let _ = Value::Null;
  Ok(())
}
