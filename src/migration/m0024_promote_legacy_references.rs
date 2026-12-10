//! 23 to 24: promote legacy `metadata.custom.reply_*` fields into first-class top-level
//! `metadata.{references, reference_sources, input_text, input_parts}` and normalize
//! `UpstreamCompactionCompleted` to an empty object variant.

use super::Data;
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Map, Value, json};
use std::collections::{HashMap, HashSet};

pub const SUMMARY: &str =
  "promote legacy custom reply references to first-class metadata and normalize compaction events";

const EVENT_KIND: &str = "wish_core::session::history::event::SessionEvent";
const ENTRY_KIND: &str = "wish_core::session::history::entry::Entry";

fn has_table(db: &Connection, name: &str) -> Result<bool, String> {
  db.query_row("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1", [name], |_| Ok(()))
    .optional()
    .map(|row| row.is_some())
    .map_err(|error| error.to_string())
}

fn contains_bytes(haystack: &[u8], needle: &[u8]) -> bool {
  !needle.is_empty() && haystack.windows(needle.len()).any(|window| window == needle)
}

fn tokenize_draft(draft: &str, attachments: &[Value], references: &[Value]) -> Vec<Value> {
  let mut ref_tokens: HashMap<String, usize> = HashMap::new();
  for (index, reference) in references.iter().enumerate() {
    if let Some(id) = reference.get("id").and_then(Value::as_str) {
      ref_tokens.entry(format!("<reply-{id}>")).or_insert(index);
    }
  }
  let mut att_tokens: HashMap<&str, usize> = HashMap::new();
  for (index, attachment) in attachments.iter().enumerate() {
    if let Some(placeholder) = attachment.get("placeholder").and_then(Value::as_str)
      && !placeholder.is_empty()
    {
      att_tokens.entry(placeholder).or_insert(index);
    }
  }

  let mut parts: Vec<Value> = Vec::new();
  let mut placed_atts: HashSet<usize> = HashSet::new();
  let mut placed_refs: HashSet<usize> = HashSet::new();
  let mut offset = 0usize;

  for (index, _) in draft.match_indices('<') {
    if index < offset {
      continue;
    }
    let Some(end) = draft.as_bytes()[index..]
      .iter()
      .take(80)
      .position(|byte| *byte == b'>')
      .map(|end| index + end + 1)
    else {
      continue;
    };
    let token = &draft[index..end];
    let replacement = if let Some(&ref_index) = ref_tokens.get(token) {
      placed_refs.insert(ref_index);
      Some(json!({"type": "reference", "index": ref_index}))
    } else if let Some(&att_index) = att_tokens.get(token) {
      placed_atts.insert(att_index);
      Some(json!({"type": "attachment", "index": att_index}))
    } else {
      None
    };
    let Some(part) = replacement else {
      continue;
    };
    if offset < index {
      parts.push(json!({"type": "text", "text": &draft[offset..index]}));
    }
    parts.push(part);
    offset = end;
  }
  if offset < draft.len() {
    parts.push(json!({"type": "text", "text": &draft[offset..]}));
  }
  for (index, attachment) in attachments.iter().enumerate() {
    let has_placeholder =
      attachment.get("placeholder").and_then(Value::as_str).is_some_and(|p| !p.is_empty());
    if !has_placeholder && !placed_atts.contains(&index) {
      parts.push(json!({"type": "attachment", "index": index}));
    }
  }
  for index in 0..references.len() {
    if !placed_refs.contains(&index) {
      parts.push(json!({"type": "reference", "index": index}));
    }
  }
  parts
}

fn promote_metadata(metadata: &mut Value) -> bool {
  let Some(meta_obj) = metadata.as_object_mut() else {
    return false;
  };
  let Some(custom_obj) = meta_obj.get_mut("custom").and_then(Value::as_object_mut) else {
    return false;
  };
  let legacy_refs = custom_obj.remove("reply_references");
  let legacy_sources = custom_obj.remove("reply_sources");
  let legacy_draft = custom_obj.remove("reply_draft");
  if legacy_refs.is_none() && legacy_sources.is_none() && legacy_draft.is_none() {
    return false;
  }
  if custom_obj.is_empty() {
    meta_obj.insert("custom".into(), Value::Null);
  }

  if let Some(refs) = legacy_refs.filter(Value::is_array)
    && !meta_obj.contains_key("references")
  {
    meta_obj.insert("references".into(), refs);
  }

  if let Some(sources) = legacy_sources.filter(Value::is_object)
    && !meta_obj.contains_key("reference_sources")
  {
    meta_obj.insert("reference_sources".into(), sources);
  } else if !meta_obj.contains_key("reference_sources")
    && let Some(refs) = meta_obj.get("references").and_then(Value::as_array)
  {
    let mut derived = Map::new();
    for reference in refs {
      if let Some(source) = reference.get("source").and_then(Value::as_str) {
        derived.insert(source.to_owned(), Value::Bool(true));
      }
    }
    if !derived.is_empty() {
      meta_obj.insert("reference_sources".into(), Value::Object(derived));
    }
  }

  if let Some(draft) = legacy_draft.and_then(|v| v.as_str().map(str::to_owned)) {
    let references: Vec<Value> =
      meta_obj.get("references").and_then(Value::as_array).cloned().unwrap_or_default();
    let crop_ids: HashSet<&str> = references
      .iter()
      .filter(|r| r.get("region").is_some_and(Value::is_object))
      .filter_map(|r| r.get("imageId").and_then(Value::as_str))
      .collect();

    if let Some(attachments) = meta_obj.get_mut("attachments").and_then(Value::as_array_mut) {
      attachments.retain(|att| {
        let is_crop = att.get("id").and_then(Value::as_str).is_some_and(|id| crop_ids.contains(id));
        if !is_crop {
          return true;
        }
        att
          .get("placeholder")
          .and_then(Value::as_str)
          .is_some_and(|placeholder| draft.contains(placeholder))
      });
    }

    let attachments: Vec<Value> =
      meta_obj.get("attachments").and_then(Value::as_array).cloned().unwrap_or_default();
    let parts = tokenize_draft(&draft, &attachments, &references);
    meta_obj.insert("input_text".into(), Value::String(draft));
    meta_obj.insert("input_parts".into(), Value::Array(parts));
  }

  true
}

pub fn apply(data: &mut Data) -> Result<(), String> {
  let Some(wish) = data.wish else { return Ok(()) };
  if !has_table(wish, "wish_items")? || !has_table(wish, "wish_lists")? {
    return Ok(());
  }

  let mut update_item = wish
    .prepare("UPDATE wish_items SET value = ?1 WHERE list = ?2 AND position = ?3")
    .map_err(|error| error.to_string())?;

  // 1. Normalize `UpstreamCompactionCompleted: null` -> `{}` on event rows.
  let event_lists: Vec<i64> = wish
    .prepare(
      "SELECT k.id FROM wish_list_keys k
       JOIN wish_lists l ON l.name = k.name
       WHERE l.kind = ?1",
    )
    .and_then(|mut stmt| {
      stmt.query_map([EVENT_KIND], |row| row.get::<_, i64>(0))?.collect::<Result<Vec<_>, _>>()
    })
    .map_err(|error| error.to_string())?;

  for list_id in event_lists {
    let mut updates: Vec<(i64, Vec<u8>)> = Vec::new();
    {
      let mut query = wish
        .prepare("SELECT position, value FROM wish_items WHERE list = ?1 AND length(value) > 0")
        .map_err(|error| error.to_string())?;
      let mut rows = query.query([list_id]).map_err(|error| error.to_string())?;
      while let Some(row) = rows.next().map_err(|error| error.to_string())? {
        let position = row.get::<_, i64>(0).map_err(|error| error.to_string())?;
        let bytes = row
          .get_ref(1)
          .map_err(|error| error.to_string())?
          .as_bytes()
          .map_err(|error| error.to_string())?;
        if !contains_bytes(bytes, b"\"UpstreamCompactionCompleted\"") {
          continue;
        }
        let mut value: Value = serde_json::from_slice(bytes).map_err(|error| error.to_string())?;
        if let Some(upstream) =
          value.as_object_mut().and_then(|obj| obj.get_mut("UpstreamCompactionCompleted"))
          && !upstream.is_object()
        {
          *upstream = Value::Object(Map::new());
          let encoded = serde_json::to_vec(&value).map_err(|error| error.to_string())?;
          updates.push((position, encoded));
        }
      }
    }
    for (position, encoded) in updates {
      update_item
        .execute(params![encoded.as_slice(), list_id, position])
        .map_err(|error| error.to_string())?;
    }
  }

  // 2. Promote legacy `custom.reply_*` on Entry rows.
  let entry_lists: Vec<i64> = wish
    .prepare(
      "SELECT k.id FROM wish_list_keys k
       JOIN wish_lists l ON l.name = k.name
       WHERE l.kind = ?1",
    )
    .and_then(|mut stmt| {
      stmt.query_map([ENTRY_KIND], |row| row.get::<_, i64>(0))?.collect::<Result<Vec<_>, _>>()
    })
    .map_err(|error| error.to_string())?;

  for list_id in entry_lists {
    let mut updates: Vec<(i64, Vec<u8>)> = Vec::new();
    {
      let mut query = wish
        .prepare("SELECT position, value FROM wish_items WHERE list = ?1 AND length(value) > 0")
        .map_err(|error| error.to_string())?;
      let mut rows = query.query([list_id]).map_err(|error| error.to_string())?;
      while let Some(row) = rows.next().map_err(|error| error.to_string())? {
        let position = row.get::<_, i64>(0).map_err(|error| error.to_string())?;
        let bytes = row
          .get_ref(1)
          .map_err(|error| error.to_string())?
          .as_bytes()
          .map_err(|error| error.to_string())?;
        if !(contains_bytes(bytes, b"reply_references")
          || contains_bytes(bytes, b"reply_sources")
          || contains_bytes(bytes, b"reply_draft"))
        {
          continue;
        }
        let mut value: Value = serde_json::from_slice(bytes).map_err(|error| error.to_string())?;
        let Some(metadata) = value
          .get_mut("message")
          .and_then(|msg| msg.get_mut("User"))
          .and_then(|user| user.get_mut("metadata"))
        else {
          continue;
        };
        if promote_metadata(metadata) {
          let encoded = serde_json::to_vec(&value).map_err(|error| error.to_string())?;
          updates.push((position, encoded));
        }
      }
    }
    for (position, encoded) in updates {
      update_item
        .execute(params![encoded.as_slice(), list_id, position])
        .map_err(|error| error.to_string())?;
    }
  }

  // 3. Promote matching metadata JSON in wish_history_index.
  if has_table(wish, "wish_history_index")? {
    let rows: Vec<(i64, String)> = wish
      .prepare(
        "SELECT id, metadata FROM wish_history_index
         WHERE instr(metadata, 'reply_references') > 0
            OR instr(metadata, 'reply_sources') > 0
            OR instr(metadata, 'reply_draft') > 0",
      )
      .and_then(|mut stmt| {
        stmt
          .query_map([], |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?)))?
          .collect::<Result<Vec<_>, _>>()
      })
      .map_err(|error| error.to_string())?;

    let mut update_index = wish
      .prepare("UPDATE wish_history_index SET metadata = ?1 WHERE id = ?2")
      .map_err(|error| error.to_string())?;
    for (id, raw) in rows {
      let mut metadata: Value = serde_json::from_str(&raw).map_err(|error| error.to_string())?;
      if promote_metadata(&mut metadata) {
        let encoded = serde_json::to_string(&metadata).map_err(|error| error.to_string())?;
        update_index.execute(params![encoded, id]).map_err(|error| error.to_string())?;
      }
    }
  }

  Ok(())
}
