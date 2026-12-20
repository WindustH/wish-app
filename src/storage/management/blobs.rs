//! Session-scoped blob, virtual folder, and bookmark metadata in `management.sqlite`.
//! Real uploaded/stored file bodies remain on disk at `<data_dir>/blobs/<owner_id>/<blob_id>`.
//! Links and websites live solely in SQLite with no disk sidecars or pseudo-files.
use super::ManagementStore;
use crate::storage::{
  blobs::{
    WEBSITE_MIME, is_blob_id,
    library::{BatchOutcome, Entry, Folder, Patch, bookmarks::Bookmark},
  },
  repository_error::RepositoryError,
};
use rusqlite::{Connection, OptionalExtension, Transaction, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, HashSet};

pub(super) const SCHEMA: &str = "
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
  CREATE TRIGGER IF NOT EXISTS deferred_blob_remove AFTER DELETE ON blobs
    BEGIN DELETE FROM deferred_cleanup WHERE session=OLD.owner_id AND name=OLD.blob_id; END;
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
";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum BlobKind {
  File,
  Link,
  Website,
}

impl BlobKind {
  pub fn as_str(self) -> &'static str {
    match self {
      Self::File => "file",
      Self::Link => "link",
      Self::Website => "website",
    }
  }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct BlobRecord {
  pub blob_id: String,
  pub kind: BlobKind,
  pub mime_type: String,
  pub byte_count: u64,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub source_path: Option<String>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub url: Option<String>,
  #[serde(default)]
  pub visible: bool,
  #[serde(default)]
  pub pinned: bool,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub name: Option<String>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub display_name: Option<String>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub folder_id: Option<String>,
  #[serde(default)]
  pub modified_at: u64,
  #[serde(default)]
  pub library_recorded: bool,
}

impl BlobRecord {
  pub fn entry(&self) -> Entry {
    Entry {
      visible: self.visible,
      pinned: self.pinned,
      name: self.name.clone(),
      display_name: self.display_name.clone(),
    }
  }
}

/// Complete portable snapshot of one owner's SQLite blob metadata (used by archive export & restore).
#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub struct OwnerBlobSnapshot {
  pub version: u8,
  #[serde(default)]
  pub blobs: Vec<BlobRecord>,
  #[serde(default)]
  pub folders: Vec<Folder>,
  #[serde(default)]
  pub bookmarks: Vec<Bookmark>,
}

fn now_ms() -> u64 {
  crate::utils::time::Timestamp::now().0
}

fn read_blob_row(row: &rusqlite::Row<'_>) -> rusqlite::Result<BlobRecord> {
  let kind_str: String = row.get(1)?;
  let kind = match kind_str.as_str() {
    "file" => BlobKind::File,
    "link" => BlobKind::Link,
    "website" => BlobKind::Website,
    _ => {
      return Err(rusqlite::Error::InvalidColumnType(
        1,
        "kind".into(),
        rusqlite::types::Type::Text,
      ));
    }
  };
  Ok(BlobRecord {
    blob_id: row.get(0)?,
    kind,
    mime_type: row.get(2)?,
    byte_count: row.get::<_, i64>(3)?.max(0) as u64,
    source_path: row.get(4)?,
    url: row.get(5)?,
    visible: row.get::<_, i64>(6)? != 0,
    pinned: row.get::<_, i64>(7)? != 0,
    name: row.get(8)?,
    display_name: row.get(9)?,
    folder_id: row.get(10)?,
    modified_at: row.get::<_, i64>(11)?.max(0) as u64,
    library_recorded: row.get::<_, i64>(12)? != 0,
  })
}

fn read_folder_row(row: &rusqlite::Row<'_>) -> rusqlite::Result<Folder> {
  let aliases_json: String = row.get(4)?;
  let aliases: BTreeMap<String, String> = serde_json::from_str(&aliases_json).unwrap_or_default();
  Ok(Folder {
    id: row.get(0)?,
    name: row.get(1)?,
    parent: row.get(2)?,
    linked_path: row.get(3)?,
    aliases,
  })
}

fn read_bookmark_row(row: &rusqlite::Row<'_>) -> rusqlite::Result<Bookmark> {
  Ok(Bookmark {
    id: row.get(0)?,
    seq: row.get::<_, i64>(1)?.max(0) as u64,
    block: row.get::<_, Option<i64>>(2)?.and_then(|v| usize::try_from(v).ok()),
    start: row.get::<_, Option<i64>>(3)?.and_then(|v| usize::try_from(v).ok()),
    end: row.get::<_, Option<i64>>(4)?.and_then(|v| usize::try_from(v).ok()),
    text: row.get(5)?,
    name: row.get(6)?,
    created_at: row.get::<_, i64>(7)?.max(0) as u64,
  })
}

fn load_folders(db: &Connection, owner: &str) -> Result<BTreeMap<String, Folder>, RepositoryError> {
  let mut stmt = db.prepare(
    "SELECT id,name,parent,linked_path,aliases FROM library_folders WHERE owner_id=?1 ORDER BY id",
  )?;
  let rows = stmt.query_map([owner], read_folder_row)?;
  let mut map = BTreeMap::new();
  for row in rows {
    let folder = row?;
    map.insert(folder.id.clone(), folder);
  }
  Ok(map)
}

fn check_folder_parent(
  folders: &BTreeMap<String, Folder>,
  value: Option<&str>,
) -> Result<(), RepositoryError> {
  if value.is_some_and(|id| !folders.contains_key(id)) {
    return Err(RepositoryError::not_found());
  }
  if value.and_then(|id| folders.get(id)).is_some_and(|folder| folder.linked_path.is_some()) {
    return Err(RepositoryError::invalid("linked folders are read-only"));
  }
  Ok(())
}

fn check_folder_unique(
  folders: &BTreeMap<String, Folder>,
  name: &str,
  parent: Option<&str>,
  except: Option<&str>,
) -> Result<(), RepositoryError> {
  if folders.values().any(|folder| {
    Some(folder.id.as_str()) != except && folder.parent.as_deref() == parent && folder.name == name
  }) {
    return Err(RepositoryError::invalid("a folder with this name already exists here"));
  }
  Ok(())
}

pub(super) fn delete_owner_in_tx(tx: &Transaction<'_>, owner: &str) -> rusqlite::Result<()> {
  tx.execute("DELETE FROM blobs WHERE owner_id=?1", [owner])?;
  tx.execute("DELETE FROM library_folders WHERE owner_id=?1", [owner])?;
  tx.execute("DELETE FROM library_bookmarks WHERE owner_id=?1", [owner])?;
  Ok(())
}

pub(super) fn insert_snapshot_in_tx(
  tx: &Transaction<'_>,
  owner: &str,
  snapshot: &OwnerBlobSnapshot,
) -> Result<(), RepositoryError> {
  for folder in &snapshot.folders {
    let aliases = serde_json::to_string(&folder.aliases).map_err(RepositoryError::internal)?;
    tx.execute(
      "INSERT INTO library_folders(owner_id,id,name,parent,linked_path,aliases) VALUES(?1,?2,?3,?4,?5,?6)",
      params![owner, folder.id, folder.name, folder.parent, folder.linked_path, aliases],
    )?;
  }
  for blob in &snapshot.blobs {
    tx.execute(
      "INSERT INTO blobs(owner_id,blob_id,kind,mime_type,byte_count,source_path,url,visible,pinned,name,display_name,folder_id,modified_at,library_recorded)
       VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14)",
      params![
        owner,
        blob.blob_id,
        blob.kind.as_str(),
        blob.mime_type,
        blob.byte_count as i64,
        blob.source_path,
        blob.url,
        i64::from(blob.visible),
        i64::from(blob.pinned),
        blob.name,
        blob.display_name,
        blob.folder_id,
        blob.modified_at as i64,
        i64::from(blob.library_recorded),
      ],
    )?;
  }
  for bookmark in &snapshot.bookmarks {
    tx.execute(
      "INSERT INTO library_bookmarks(owner_id,id,seq,block,start_offset,end_offset,text,name,created_at)
       VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9)",
      params![
        owner,
        bookmark.id,
        bookmark.seq as i64,
        bookmark.block.map(|v| v as i64),
        bookmark.start.map(|v| v as i64),
        bookmark.end.map(|v| v as i64),
        bookmark.text,
        bookmark.name,
        bookmark.created_at as i64,
      ],
    )?;
  }
  Ok(())
}

impl ManagementStore {
  pub fn has_owner_blobs(&self, owner: &str) -> Result<bool, RepositoryError> {
    let db = self.lock()?;
    let exists: bool = db.query_row(
      "SELECT EXISTS(
         SELECT 1 FROM blobs WHERE owner_id=?1
         UNION ALL SELECT 1 FROM library_folders WHERE owner_id=?1
         UNION ALL SELECT 1 FROM library_bookmarks WHERE owner_id=?1
       )",
      [owner],
      |r| r.get(0),
    )?;
    Ok(exists)
  }

  pub fn delete_owner_blobs(&self, owner: &str) -> Result<(), RepositoryError> {
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    delete_owner_in_tx(&tx, owner)?;
    tx.commit()?;
    Ok(())
  }

  pub fn blob_exists(&self, owner: &str, blob_id: &str) -> Result<bool, RepositoryError> {
    if !is_blob_id(blob_id) {
      return Ok(false);
    }
    let db = self.lock()?;
    let exists: bool = db.query_row(
      "SELECT EXISTS(SELECT 1 FROM blobs WHERE owner_id=?1 AND blob_id=?2)",
      params![owner, blob_id],
      |r| r.get(0),
    )?;
    Ok(exists)
  }

  pub fn get_blob(
    &self,
    owner: &str,
    blob_id: &str,
  ) -> Result<Option<BlobRecord>, RepositoryError> {
    if !is_blob_id(blob_id) {
      return Ok(None);
    }
    let db = self.lock()?;
    Ok(
      db.query_row(
        "SELECT blob_id,kind,mime_type,byte_count,source_path,url,visible,pinned,name,display_name,folder_id,modified_at,library_recorded
         FROM blobs WHERE owner_id=?1 AND blob_id=?2",
        params![owner, blob_id],
        read_blob_row,
      )
      .optional()?,
    )
  }

  pub fn list_owner_blobs(&self, owner: &str) -> Result<Vec<BlobRecord>, RepositoryError> {
    let db = self.lock()?;
    let mut stmt = db.prepare(
      "SELECT blob_id,kind,mime_type,byte_count,source_path,url,visible,pinned,name,display_name,folder_id,modified_at,library_recorded
       FROM blobs WHERE owner_id=?1 ORDER BY pinned DESC, modified_at DESC, blob_id DESC",
    )?;
    let rows = stmt.query_map([owner], read_blob_row)?;
    Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
  }

  pub fn owner_blob_snapshot(&self, owner: &str) -> Result<OwnerBlobSnapshot, RepositoryError> {
    let db = self.lock()?;
    let blobs = {
      let mut stmt = db.prepare(
        "SELECT blob_id,kind,mime_type,byte_count,source_path,url,visible,pinned,name,display_name,folder_id,modified_at,library_recorded
         FROM blobs WHERE owner_id=?1 ORDER BY blob_id",
      )?;
      let rows = stmt.query_map([owner], read_blob_row)?;
      rows.collect::<rusqlite::Result<Vec<_>>>()?
    };
    let folders: Vec<Folder> = load_folders(&db, owner)?.into_values().collect();
    let bookmarks = {
      let mut stmt = db.prepare(
        "SELECT id,seq,block,start_offset,end_offset,text,name,created_at
         FROM library_bookmarks WHERE owner_id=?1 ORDER BY created_at DESC, id DESC",
      )?;
      let rows = stmt.query_map([owner], read_bookmark_row)?;
      rows.collect::<rusqlite::Result<Vec<_>>>()?
    };
    Ok(OwnerBlobSnapshot { version: 1, blobs, folders, bookmarks })
  }

  pub fn subset_blob_snapshot(
    &self,
    owner: &str,
    ids: &[String],
  ) -> Result<OwnerBlobSnapshot, RepositoryError> {
    let db = self.lock()?;
    let mut blobs = Vec::new();
    let mut stmt = db.prepare(
      "SELECT blob_id,kind,mime_type,byte_count,source_path,url,visible,pinned,name,display_name,folder_id,modified_at,library_recorded
       FROM blobs WHERE owner_id=?1 AND blob_id=?2",
    )?;
    for id in ids {
      if let Some(record) = stmt.query_row(params![owner, id], read_blob_row).optional()? {
        blobs.push(record);
      }
    }
    Ok(OwnerBlobSnapshot { version: 1, blobs, folders: Vec::new(), bookmarks: Vec::new() })
  }

  /// Register or refresh a real stored file's core metadata without clobbering user Library choices.
  pub fn upsert_file_blob(
    &self,
    owner: &str,
    blob_id: &str,
    mime_type: &str,
    byte_count: u64,
  ) -> Result<(), RepositoryError> {
    let now = now_ms() as i64;
    let db = self.lock()?;
    db.execute(
      "INSERT INTO blobs(owner_id,blob_id,kind,mime_type,byte_count,visible,pinned,modified_at)
       VALUES(?1,?2,'file',?3,?4,0,0,?5)
       ON CONFLICT(owner_id,blob_id) DO UPDATE SET
         kind='file',
         mime_type=excluded.mime_type,
         byte_count=excluded.byte_count,
         source_path=NULL,
         url=NULL,
         modified_at=excluded.modified_at",
      params![owner, blob_id, mime_type, byte_count as i64, now],
    )?;
    Ok(())
  }

  /// Register a normalized model input blob only if not already present (never overwrites an upload's visibility/name).
  pub fn insert_input_blob_if_absent(
    &self,
    owner: &str,
    blob_id: &str,
    mime_type: &str,
    byte_count: u64,
  ) -> Result<(), RepositoryError> {
    let now = now_ms() as i64;
    let db = self.lock()?;
    db.execute(
      "INSERT OR IGNORE INTO blobs(owner_id,blob_id,kind,mime_type,byte_count,visible,pinned,modified_at)
       VALUES(?1,?2,'file',?3,?4,0,0,?5)",
      params![owner, blob_id, mime_type, byte_count as i64, now],
    )?;
    Ok(())
  }

  /// Register or refresh a local file link in SQLite without writing any disk sidecar.
  pub fn upsert_link_blob(
    &self,
    owner: &str,
    blob_id: &str,
    source_path: &str,
    mime_type: &str,
    byte_count: u64,
  ) -> Result<(), RepositoryError> {
    let now = now_ms() as i64;
    let db = self.lock()?;
    db.execute(
      "INSERT INTO blobs(owner_id,blob_id,kind,mime_type,byte_count,source_path,visible,pinned,modified_at)
       VALUES(?1,?2,'link',?3,?4,?5,0,0,?6)
       ON CONFLICT(owner_id,blob_id) DO UPDATE SET
         kind='link',
         mime_type=excluded.mime_type,
         byte_count=excluded.byte_count,
         source_path=excluded.source_path,
         url=NULL,
         modified_at=excluded.modified_at",
      params![owner, blob_id, mime_type, byte_count as i64, source_path, now],
    )?;
    Ok(())
  }

  /// Register a website resource purely in SQLite (atomically with folder placement and visibility).
  pub fn create_website_blob(
    &self,
    owner: &str,
    blob_id: &str,
    url: &str,
    name: String,
    parent: Option<String>,
  ) -> Result<BlobRecord, RepositoryError> {
    let now = now_ms();
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let folders = load_folders(&tx, owner)?;
    check_folder_parent(&folders, parent.as_deref())?;
    tx.execute(
      "INSERT INTO blobs(owner_id,blob_id,kind,mime_type,byte_count,url,visible,pinned,name,folder_id,modified_at,library_recorded)
       VALUES(?1,?2,'website',?3,0,?4,1,0,?5,?6,?7,1)",
      params![owner, blob_id, WEBSITE_MIME, url, name, parent, now as i64],
    )?;
    tx.commit()?;
    Ok(BlobRecord {
      blob_id: blob_id.to_owned(),
      kind: BlobKind::Website,
      mime_type: WEBSITE_MIME.into(),
      byte_count: 0,
      source_path: None,
      url: Some(url.to_owned()),
      visible: true,
      pinned: false,
      name: Some(name),
      display_name: None,
      folder_id: parent,
      modified_at: now,
      library_recorded: true,
    })
  }

  /// Copy one blob's metadata into another owner (used by cross-session peer message `receive`).
  pub fn copy_blob_metadata(
    &self,
    source_owner: &str,
    target_owner: &str,
    blob_id: &str,
  ) -> Result<Option<BlobRecord>, RepositoryError> {
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let Some(record) = tx
      .query_row(
        "SELECT blob_id,kind,mime_type,byte_count,source_path,url,visible,pinned,name,display_name,folder_id,modified_at,library_recorded
         FROM blobs WHERE owner_id=?1 AND blob_id=?2",
        params![source_owner, blob_id],
        read_blob_row,
      )
      .optional()?
    else {
      return Ok(None);
    };
    tx.execute(
      "INSERT OR IGNORE INTO blobs(owner_id,blob_id,kind,mime_type,byte_count,source_path,url,visible,pinned,name,display_name,folder_id,modified_at)
       VALUES(?1,?2,?3,?4,?5,?6,?7,0,0,?8,?9,NULL,?10)",
      params![
        target_owner,
        record.blob_id,
        record.kind.as_str(),
        record.mime_type,
        record.byte_count as i64,
        record.source_path,
        record.url,
        record.name,
        record.display_name,
        now_ms() as i64,
      ],
    )?;
    tx.commit()?;
    Ok(Some(record))
  }

  /// Fork inherits blobs and virtual folders (never bookmarks, whose history sequences change).
  pub fn inherit_owner_blobs(
    &self,
    source_owner: &str,
    target_owner: &str,
  ) -> Result<Vec<BlobRecord>, RepositoryError> {
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let blobs = {
      let mut stmt = tx.prepare(
        "SELECT blob_id,kind,mime_type,byte_count,source_path,url,visible,pinned,name,display_name,folder_id,modified_at,library_recorded
         FROM blobs WHERE owner_id=?1 ORDER BY blob_id",
      )?;
      let rows = stmt.query_map([source_owner], read_blob_row)?;
      rows.collect::<rusqlite::Result<Vec<_>>>()?
    };
    let folders: Vec<Folder> = load_folders(&tx, source_owner)?.into_values().collect();
    delete_owner_in_tx(&tx, target_owner)?;
    insert_snapshot_in_tx(
      &tx,
      target_owner,
      &OwnerBlobSnapshot { version: 1, blobs: blobs.clone(), folders, bookmarks: Vec::new() },
    )?;
    tx.commit()?;
    Ok(blobs)
  }

  /// Publish the new immutable transcript and retire only the visible previous revision.
  /// Keep historical file links valid and transfer folder, pin and custom title atomically.
  pub fn publish_side_chat(
    &self,
    owner: &str,
    id: &str,
    previous: &str,
    name: Option<String>,
  ) -> Result<(), RepositoryError> {
    use crate::storage::blobs::SIDE_CHAT_MIME;
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let old = tx.query_row(
      "SELECT blob_id,kind,mime_type,byte_count,source_path,url,visible,pinned,name,display_name,folder_id,modified_at,library_recorded
       FROM blobs WHERE owner_id=?1 AND blob_id=?2 AND kind='file' AND mime_type=?3",
      params![owner, previous, SIDE_CHAT_MIME], read_blob_row,
    ).optional()?;
    let (visible, pinned, title, display, folder) = old
      .map(|old| (old.visible, old.pinned, old.name, old.display_name, old.folder_id))
      .unwrap_or((true, false, None, None, None));
    let changed = tx.execute(
      "UPDATE blobs SET visible=?3,pinned=?4,name=?5,display_name=?6,folder_id=?7,library_recorded=1
       WHERE owner_id=?1 AND blob_id=?2 AND kind='file' AND mime_type=?8 AND library_recorded=0",
      params![owner,id,visible,pinned,title.or(name),display,folder,SIDE_CHAT_MIME],
    )?;
    // A retry after losing the response must not undo later changes to this item.
    if changed == 1 && previous != id {
      tx.execute("UPDATE blobs SET visible=0,pinned=0,folder_id=NULL WHERE owner_id=?1 AND blob_id=?2 AND kind='file' AND mime_type=?3",params![owner,previous,SIDE_CHAT_MIME])?;
    }
    tx.commit()?;
    Ok(())
  }

  pub fn record_blob_library(
    &self,
    owner: &str,
    blob_id: &str,
    name: Option<String>,
    temporary: bool,
    display_name: Option<String>,
    parent: Option<Option<String>>,
  ) -> Result<(), RepositoryError> {
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    if let Some(ref parent) = parent {
      let folders = load_folders(&tx, owner)?;
      check_folder_parent(&folders, parent.as_deref())?;
    }
    struct LibraryItem {
      visible: i64,
      name: Option<String>,
      display_name: Option<String>,
      folder: Option<String>,
    }
    let current = tx
      .query_row(
        "SELECT visible,name,display_name,folder_id FROM blobs WHERE owner_id=?1 AND blob_id=?2",
        params![owner, blob_id],
        |r| {
          Ok(LibraryItem {
            visible: r.get(0)?,
            name: r.get(1)?,
            display_name: r.get(2)?,
            folder: r.get(3)?,
          })
        },
      )
      .optional()?
      .ok_or_else(RepositoryError::not_found)?;
    let next_visible = if temporary { current.visible } else { 1 };
    let next_name = if temporary { current.name.or(name) } else { name.or(current.name) };
    let next_display = current.display_name.or(display_name);
    let next_folder = parent.unwrap_or(current.folder);
    tx.execute(
      "UPDATE blobs SET visible=?1,name=?2,display_name=?3,folder_id=?4,library_recorded=1 WHERE owner_id=?5 AND blob_id=?6",
      params![next_visible, next_name, next_display, next_folder, owner, blob_id],
    )?;
    tx.commit()?;
    Ok(())
  }

  pub fn record_input_blobs(
    &self,
    owner: &str,
    additions: BTreeMap<String, Entry>,
  ) -> Result<(), RepositoryError> {
    if additions.is_empty() {
      return Ok(());
    }
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    for (id, entry) in additions {
      let existing: Option<(i64, Option<String>)> = tx
        .query_row(
          "SELECT library_recorded,name FROM blobs WHERE owner_id=?1 AND blob_id=?2",
          params![owner, id],
          |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
      if let Some((recorded, cur_name)) = existing {
        if recorded == 0 {
          tx.execute(
            "UPDATE blobs SET visible=?1, name=COALESCE(name, ?2), library_recorded=1 WHERE owner_id=?3 AND blob_id=?4",
            params![i64::from(entry.visible), entry.name, owner, id],
          )?;
        } else if cur_name.is_none() && entry.name.is_some() {
          tx.execute(
            "UPDATE blobs SET name=?1 WHERE owner_id=?2 AND blob_id=?3",
            params![entry.name, owner, id],
          )?;
        }
      }
    }
    tx.commit()?;
    Ok(())
  }

  pub fn update_blob_library(
    &self,
    owner: &str,
    blob_id: &str,
    patch: Patch,
  ) -> Result<Entry, RepositoryError> {
    if !is_blob_id(blob_id) {
      return Err(RepositoryError::not_found());
    }
    if patch.visible.is_none() && patch.pinned.is_none() && patch.display_name.is_none() {
      return Err(RepositoryError::invalid("supply visible, pinned or display_name"));
    }
    let display_name = patch
      .display_name
      .as_deref()
      .map(crate::storage::blobs::library::display_name)
      .transpose()?;
    if patch.visible == Some(false) && patch.pinned == Some(true) {
      return Err(RepositoryError::invalid("a hidden Library item cannot be pinned"));
    }
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let row = tx
      .query_row(
        "SELECT visible,pinned,name,display_name FROM blobs WHERE owner_id=?1 AND blob_id=?2",
        params![owner, blob_id],
        |r| {
          Ok(Entry {
            visible: r.get::<_, i64>(0)? != 0,
            pinned: r.get::<_, i64>(1)? != 0,
            name: r.get(2)?,
            display_name: r.get(3)?,
          })
        },
      )
      .optional()?;
    let Some(mut entry) = row else {
      return Err(RepositoryError::not_found());
    };
    if let Some(name) = display_name {
      entry.display_name = Some(name);
    }
    if let Some(visible) = patch.visible {
      entry.visible = visible;
      if !visible {
        entry.pinned = false;
      }
    }
    if let Some(pinned) = patch.pinned {
      entry.pinned = pinned;
      if pinned {
        entry.visible = true;
      }
    }
    tx.execute(
      "UPDATE blobs SET visible=?1,pinned=?2,display_name=?3,library_recorded=1 WHERE owner_id=?4 AND blob_id=?5",
      params![i64::from(entry.visible), i64::from(entry.pinned), entry.display_name, owner, blob_id],
    )?;
    tx.commit()?;
    Ok(entry)
  }

  pub fn update_blob_library_batch(
    &self,
    owner: &str,
    ids: &[String],
    patch: Patch,
  ) -> Result<BatchOutcome<(String, Entry)>, RepositoryError> {
    if patch.visible.is_none() && patch.pinned.is_none() && patch.display_name.is_none() {
      return Err(RepositoryError::invalid("supply visible, pinned or display_name"));
    }
    let display_name = patch
      .display_name
      .as_deref()
      .map(crate::storage::blobs::library::display_name)
      .transpose()?;
    if patch.visible == Some(false) && patch.pinned == Some(true) {
      return Err(RepositoryError::invalid("a hidden Library item cannot be pinned"));
    }
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let mut succeeded = Vec::new();
    let mut failed = Vec::new();
    for id in ids {
      if !is_blob_id(id) {
        failed.push((id.clone(), RepositoryError::not_found()));
        continue;
      }
      let row = tx
        .query_row(
          "SELECT visible,pinned,name,display_name FROM blobs WHERE owner_id=?1 AND blob_id=?2",
          params![owner, id],
          |r| {
            Ok(Entry {
              visible: r.get::<_, i64>(0)? != 0,
              pinned: r.get::<_, i64>(1)? != 0,
              name: r.get(2)?,
              display_name: r.get(3)?,
            })
          },
        )
        .optional()?;
      let Some(mut entry) = row else {
        failed.push((id.clone(), RepositoryError::not_found()));
        continue;
      };
      if let Some(name) = &display_name {
        entry.display_name = Some(name.clone());
      }
      if let Some(visible) = patch.visible {
        entry.visible = visible;
        if !visible {
          entry.pinned = false;
        }
      }
      if let Some(pinned) = patch.pinned {
        entry.pinned = pinned;
        if pinned {
          entry.visible = true;
        }
      }
      tx.execute(
        "UPDATE blobs SET visible=?1,pinned=?2,display_name=?3,library_recorded=1 WHERE owner_id=?4 AND blob_id=?5",
        params![i64::from(entry.visible), i64::from(entry.pinned), entry.display_name, owner, id],
      )?;
      succeeded.push((id.clone(), entry));
    }
    tx.commit()?;
    Ok((succeeded, failed))
  }

  /// Delete a blob row from SQLite and return the removed record (if any) so the caller can remove
  /// its disk body when `kind == BlobKind::File`.
  pub fn delete_blob_row(
    &self,
    owner: &str,
    blob_id: &str,
  ) -> Result<Option<BlobRecord>, RepositoryError> {
    if !is_blob_id(blob_id) {
      return Ok(None);
    }
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let row = tx
      .query_row(
        "SELECT blob_id,kind,mime_type,byte_count,source_path,url,visible,pinned,name,display_name,folder_id,modified_at,library_recorded
         FROM blobs WHERE owner_id=?1 AND blob_id=?2",
        params![owner, blob_id],
        read_blob_row,
      )
      .optional()?;
    if row.is_some() {
      tx.execute("DELETE FROM blobs WHERE owner_id=?1 AND blob_id=?2", params![owner, blob_id])?;
    }
    tx.commit()?;
    Ok(row)
  }

  pub fn delete_blob_rows(&self, owner: &str, ids: &[String]) -> Result<(), RepositoryError> {
    if ids.is_empty() {
      return Ok(());
    }
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    for id in ids {
      tx.execute("DELETE FROM blobs WHERE owner_id=?1 AND blob_id=?2", params![owner, id])?;
    }
    tx.commit()?;
    Ok(())
  }

  // ---- Folders & linked folders ----

  pub fn list_library_folders(&self, owner: &str) -> Result<Vec<Folder>, RepositoryError> {
    let db = self.lock()?;
    Ok(load_folders(&db, owner)?.into_values().collect())
  }

  pub fn get_library_folder(
    &self,
    owner: &str,
    id: &str,
  ) -> Result<Option<Folder>, RepositoryError> {
    let db = self.lock()?;
    Ok(
      db.query_row(
        "SELECT id,name,parent,linked_path,aliases FROM library_folders WHERE owner_id=?1 AND id=?2",
        params![owner, id],
        read_folder_row,
      )
      .optional()?,
    )
  }

  pub fn check_library_folder_parent(
    &self,
    owner: &str,
    parent: Option<&str>,
  ) -> Result<(), RepositoryError> {
    let db = self.lock()?;
    let folders = load_folders(&db, owner)?;
    check_folder_parent(&folders, parent)
  }

  pub fn create_library_folder(
    &self,
    owner: &str,
    name: String,
    parent: Option<String>,
    linked_path: Option<String>,
    dedupe_link_without_name: bool,
  ) -> Result<Folder, RepositoryError> {
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let folders = load_folders(&tx, owner)?;
    check_folder_parent(&folders, parent.as_deref())?;
    if dedupe_link_without_name
      && let Some(ref lp) = linked_path
      && let Some(existing) = folders.values().find(|folder| {
        folder.parent == parent && folder.linked_path.as_deref() == Some(lp.as_str())
      })
    {
      return Ok(existing.clone());
    }
    check_folder_unique(&folders, &name, parent.as_deref(), None)?;
    if folders.len() >= 1000 {
      return Err(RepositoryError::invalid("Library folder limit reached"));
    }
    let folder = Folder {
      id: format!("folder_{}", uuid::Uuid::new_v4()),
      name,
      parent,
      linked_path,
      aliases: BTreeMap::new(),
    };
    tx.execute(
      "INSERT INTO library_folders(owner_id,id,name,parent,linked_path,aliases) VALUES(?1,?2,?3,?4,?5,'{}')",
      params![owner, folder.id, folder.name, folder.parent, folder.linked_path],
    )?;
    tx.commit()?;
    Ok(folder)
  }

  pub fn rename_library_folder(
    &self,
    owner: &str,
    id: &str,
    name: String,
  ) -> Result<Folder, RepositoryError> {
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let folders = load_folders(&tx, owner)?;
    let Some(mut folder) = folders.get(id).cloned() else {
      return Err(RepositoryError::not_found());
    };
    check_folder_unique(&folders, &name, folder.parent.as_deref(), Some(id))?;
    folder.name = name;
    tx.execute(
      "UPDATE library_folders SET name=?1 WHERE owner_id=?2 AND id=?3",
      params![folder.name, owner, id],
    )?;
    tx.commit()?;
    Ok(folder)
  }

  pub fn move_library_items(
    &self,
    owner: &str,
    ids: Vec<String>,
    folder_target: Option<String>,
  ) -> Result<(), RepositoryError> {
    if ids.is_empty() || ids.len() > 2000 {
      return Err(RepositoryError::invalid("move between 1 and 2000 Library items"));
    }
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let folders = load_folders(&tx, owner)?;
    check_folder_parent(&folders, folder_target.as_deref())?;
    let ids: HashSet<_> = ids.into_iter().collect();
    let mut cursor = folder_target.as_deref();
    let mut seen = HashSet::new();
    while let Some(id) = cursor {
      if ids.contains(id) || !seen.insert(id) {
        return Err(RepositoryError::invalid("a folder cannot be moved inside itself"));
      }
      cursor = folders.get(id).and_then(|f| f.parent.as_deref());
    }
    let mut names = HashSet::new();
    for id in &ids {
      if let Some(folder) = folders.get(id) {
        check_folder_unique(&folders, &folder.name, folder_target.as_deref(), Some(id))?;
        if !names.insert(&folder.name) {
          return Err(RepositoryError::invalid("duplicate folder names"));
        }
      } else {
        let exists: bool = is_blob_id(id)
          && tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM blobs WHERE owner_id=?1 AND blob_id=?2)",
            params![owner, id],
            |r| r.get(0),
          )?;
        if !exists {
          return Err(RepositoryError::not_found());
        }
      }
    }
    for id in &ids {
      if folders.contains_key(id) {
        tx.execute(
          "UPDATE library_folders SET parent=?1 WHERE owner_id=?2 AND id=?3",
          params![folder_target, owner, id],
        )?;
      } else {
        tx.execute(
          "UPDATE blobs SET folder_id=?1 WHERE owner_id=?2 AND blob_id=?3",
          params![folder_target, owner, id],
        )?;
      }
    }
    tx.commit()?;
    Ok(())
  }

  pub fn delete_library_folder(&self, owner: &str, id: &str) -> Result<(), RepositoryError> {
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let folders = load_folders(&tx, owner)?;
    if !folders.contains_key(id) {
      return Err(RepositoryError::not_found());
    }
    let has_child_folder = folders.values().any(|f| f.parent.as_deref() == Some(id));
    let has_child_blob: bool = tx.query_row(
      "SELECT EXISTS(SELECT 1 FROM blobs WHERE owner_id=?1 AND folder_id=?2)",
      params![owner, id],
      |r| r.get(0),
    )?;
    if has_child_folder || has_child_blob {
      return Err(RepositoryError::invalid("move the folder's contents before deleting it"));
    }
    tx.execute("DELETE FROM library_folders WHERE owner_id=?1 AND id=?2", params![owner, id])?;
    tx.commit()?;
    Ok(())
  }

  pub fn rename_linked_folder_child(
    &self,
    owner: &str,
    folder_id: &str,
    relative: &str,
    name: String,
    linked_blob_id: Option<&str>,
  ) -> Result<(), RepositoryError> {
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let Some(mut folder) = tx
      .query_row(
        "SELECT id,name,parent,linked_path,aliases FROM library_folders WHERE owner_id=?1 AND id=?2",
        params![owner, folder_id],
        read_folder_row,
      )
      .optional()?
    else {
      return Err(RepositoryError::not_found());
    };
    if !folder.aliases.contains_key(relative) && folder.aliases.len() >= 2000 {
      return Err(RepositoryError::invalid("linked folder display name limit reached"));
    }
    folder.aliases.insert(relative.to_owned(), name.clone());
    let aliases_json = serde_json::to_string(&folder.aliases).map_err(RepositoryError::internal)?;
    tx.execute(
      "UPDATE library_folders SET aliases=?1 WHERE owner_id=?2 AND id=?3",
      params![aliases_json, owner, folder_id],
    )?;
    if let Some(blob_id) = linked_blob_id {
      tx.execute(
        "UPDATE blobs SET display_name=?1 WHERE owner_id=?2 AND blob_id=?3",
        params![name, owner, blob_id],
      )?;
    }
    tx.commit()?;
    Ok(())
  }

  pub fn blob_display_names(
    &self,
    owner: &str,
    ids: &[String],
  ) -> Result<BTreeMap<String, String>, RepositoryError> {
    if ids.is_empty() {
      return Ok(BTreeMap::new());
    }
    let db = self.lock()?;
    let mut stmt = db.prepare(
      "SELECT display_name FROM blobs WHERE owner_id=?1 AND blob_id=?2 AND display_name IS NOT NULL",
    )?;
    let mut out = BTreeMap::new();
    for id in ids {
      if let Some(name) =
        stmt.query_row(params![owner, id], |r| r.get::<_, String>(0)).optional()?
      {
        out.insert(id.clone(), name);
      }
    }
    Ok(out)
  }

  // ---- Bookmarks ----

  pub fn list_bookmarks(&self, owner: &str) -> Result<Vec<Bookmark>, RepositoryError> {
    let db = self.lock()?;
    let mut stmt = db.prepare(
      "SELECT id,seq,block,start_offset,end_offset,text,name,created_at
       FROM library_bookmarks WHERE owner_id=?1 ORDER BY created_at DESC, id DESC",
    )?;
    let rows = stmt.query_map([owner], read_bookmark_row)?;
    Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
  }

  pub fn add_bookmark(&self, owner: &str, bookmark: Bookmark) -> Result<Bookmark, RepositoryError> {
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let existing = tx
      .query_row(
        "SELECT id,seq,block,start_offset,end_offset,text,name,created_at
         FROM library_bookmarks
         WHERE owner_id=?1 AND seq=?2 AND block IS ?3 AND start_offset IS ?4 AND end_offset IS ?5",
        params![
          owner,
          bookmark.seq as i64,
          bookmark.block.map(|v| v as i64),
          bookmark.start.map(|v| v as i64),
          bookmark.end.map(|v| v as i64),
        ],
        read_bookmark_row,
      )
      .optional()?;
    if let Some(existing) = existing {
      return Ok(existing);
    }
    let count: i64 =
      tx.query_row("SELECT COUNT(*) FROM library_bookmarks WHERE owner_id=?1", [owner], |r| {
        r.get(0)
      })?;
    if count >= 1000 {
      return Err(RepositoryError::invalid("Library bookmark limit reached"));
    }
    tx.execute(
      "INSERT INTO library_bookmarks(owner_id,id,seq,block,start_offset,end_offset,text,name,created_at)
       VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9)",
      params![
        owner,
        bookmark.id,
        bookmark.seq as i64,
        bookmark.block.map(|v| v as i64),
        bookmark.start.map(|v| v as i64),
        bookmark.end.map(|v| v as i64),
        bookmark.text,
        bookmark.name,
        bookmark.created_at as i64,
      ],
    )?;
    tx.commit()?;
    Ok(bookmark)
  }

  pub fn rename_bookmark(
    &self,
    owner: &str,
    id: &str,
    name: String,
  ) -> Result<Bookmark, RepositoryError> {
    let mut db = self.lock()?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let updated = tx.execute(
      "UPDATE library_bookmarks SET name=?1 WHERE owner_id=?2 AND id=?3",
      params![name, owner, id],
    )?;
    if updated == 0 {
      return Err(RepositoryError::not_found());
    }
    let result = tx.query_row(
      "SELECT id,seq,block,start_offset,end_offset,text,name,created_at
       FROM library_bookmarks WHERE owner_id=?1 AND id=?2",
      params![owner, id],
      read_bookmark_row,
    )?;
    tx.commit()?;
    Ok(result)
  }

  pub fn delete_bookmark(&self, owner: &str, id: &str) -> Result<(), RepositoryError> {
    let db = self.lock()?;
    let deleted =
      db.execute("DELETE FROM library_bookmarks WHERE owner_id=?1 AND id=?2", params![owner, id])?;
    if deleted == 0 {
      return Err(RepositoryError::not_found());
    }
    Ok(())
  }
}
