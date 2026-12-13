//! 22 to 23: eliminate duplicated event payloads, retired command_tool_result / task-poll traces,
//! and identical Reasoning display copies from `wish.sqlite`.

use super::Data;
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Map, Value};
use std::collections::HashSet;

pub const SUMMARY: &str =
  "deduplicate tool/compaction events, reasoning display copies, and command trace outputs";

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

fn outcome_status(outcome: &Value) -> Option<&'static str> {
  if let Some(unit) = outcome.as_str() {
    return (unit == "Cancelled").then_some("cancelled");
  }
  let object = outcome.as_object()?;
  if object.contains_key("Success")
    || object.contains_key("SuccessWithInput")
    || object.contains_key("SuccessWithMetadata")
    || object.contains_key("SuccessWithProjection")
  {
    return Some("success");
  }
  if let Some(report) = object.get("Report") {
    return Some(if report.get("failed") == Some(&Value::Bool(true)) {
      "failed"
    } else {
      "success"
    });
  }
  if object.contains_key("Failed") {
    return Some("failed");
  }
  if object.contains_key("Unknown") {
    return Some("unknown");
  }
  None
}

fn slim_started_arguments(arguments: &Value) -> Map<String, Value> {
  let mut fields = Map::new();
  for key in ["query", "url", "path", "model"] {
    if let Some(text) = arguments.get(key).and_then(Value::as_str) {
      fields.insert(key.into(), Value::String(text.chars().take(160).collect()));
    }
  }
  fields
}

enum EventAction {
  Keep,
  Replace(Vec<u8>),
  Retire,
}

fn transform_event(bytes: &[u8]) -> Result<EventAction, String> {
  // Fast pre-filter: skip small/unchanged events without JSON parsing.
  if !(contains_bytes(bytes, b"\"ToolStarted\"")
    || contains_bytes(bytes, b"\"ToolFinished\"")
    || contains_bytes(bytes, b"\"UpstreamCompactionCompleted\"")
    || contains_bytes(bytes, b"\"CompactionSummary\"")
    || contains_bytes(bytes, b"\"Application\""))
  {
    return Ok(EventAction::Keep);
  }
  let mut value: Value = serde_json::from_slice(bytes).map_err(|error| error.to_string())?;
  let Some(root) = value.as_object_mut() else {
    return Ok(EventAction::Keep);
  };
  let mut changed = false;

  if let Some(call) = root.get_mut("ToolStarted").and_then(Value::as_object_mut) {
    if let Some(arguments) = call.get("arguments") {
      let trimmed = slim_started_arguments(arguments);
      if trimmed.is_empty() {
        call.remove("arguments");
        changed = true;
      } else {
        let replacement = Value::Object(trimmed);
        if *arguments != replacement {
          call.insert("arguments".into(), replacement);
          changed = true;
        }
      }
    }
  } else if let Some(finished) = root.get_mut("ToolFinished").and_then(Value::as_object_mut) {
    if let Some(call) = finished.get_mut("call").and_then(Value::as_object_mut)
      && call.remove("arguments").is_some()
    {
      changed = true;
    }
    if let Some(outcome) = finished.remove("outcome") {
      changed = true;
      if !finished.contains_key("status")
        && let Some(status) = outcome_status(&outcome)
      {
        finished.insert("status".into(), Value::String(status.into()));
      }
    }
  } else if let Some(upstream) = root.get_mut("UpstreamCompactionCompleted") {
    let empty = Value::Object(Map::new());
    if *upstream != empty {
      *upstream = empty;
      changed = true;
    }
  } else if let Some(summary) = root.get_mut("CompactionSummary").and_then(Value::as_object_mut) {
    if summary.remove("response").is_some() {
      changed = true;
    }
  } else if let Some(app) = root.get_mut("Application").and_then(Value::as_object_mut) {
    match app.get("type").and_then(Value::as_str) {
      Some("command_tool_result") => return Ok(EventAction::Retire),
      Some("command_tool_use") => {
        let is_task_poll = app.get("name").and_then(Value::as_str) == Some("task")
          && app.get("arguments").and_then(|args| args.get("action")).and_then(Value::as_str)
            == Some("execute")
          && app
            .get("arguments")
            .and_then(|args| args.get("operation"))
            .and_then(|op| op.get("operation"))
            .and_then(Value::as_str)
            == Some("poll");
        if is_task_poll {
          return Ok(EventAction::Retire);
        }
        if app.remove("call_id").is_some() {
          changed = true;
        }
      }
      _ => {}
    }
  }

  if !changed {
    return Ok(EventAction::Keep);
  }
  let encoded = serde_json::to_vec(&value).map_err(|error| error.to_string())?;
  Ok(EventAction::Replace(encoded))
}

fn transform_entry(bytes: &[u8]) -> Result<Option<Vec<u8>>, String> {
  if !contains_bytes(bytes, b"\"Reasoning\"") || !contains_bytes(bytes, b"\"display\"") {
    return Ok(None);
  }
  let mut value: Value = serde_json::from_slice(bytes).map_err(|error| error.to_string())?;
  let Some(reasoning) = value
    .get_mut("message")
    .and_then(|msg| msg.get_mut("Reasoning"))
    .and_then(Value::as_object_mut)
  else {
    return Ok(None);
  };
  let same = match (
    reasoning.get("plaintext").and_then(Value::as_str),
    reasoning.get("display").and_then(Value::as_str),
  ) {
    (Some(plaintext), Some(display)) => plaintext == display,
    _ => false,
  };
  if !same {
    return Ok(None);
  }
  reasoning.remove("display");
  let encoded = serde_json::to_vec(&value).map_err(|error| error.to_string())?;
  Ok(Some(encoded))
}

pub fn apply(data: &mut Data) -> Result<(), String> {
  let Some(wish) = data.wish else { return Ok(()) };
  if !has_table(wish, "wish_items")? || !has_table(wish, "wish_lists")? {
    return Ok(());
  }
  let has_history_index = has_table(wish, "wish_history_index")?;

  let event_lists: Vec<(i64, String)> = wish
    .prepare(
      "SELECT k.id, k.name FROM wish_list_keys k
       JOIN wish_lists l ON l.name = k.name
       WHERE l.kind = ?1",
    )
    .and_then(|mut stmt| {
      stmt
        .query_map([EVENT_KIND], |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?)))?
        .collect::<Result<Vec<_>, _>>()
    })
    .map_err(|error| error.to_string())?;

  let mut update_item = wish
    .prepare("UPDATE wish_items SET value = ?1 WHERE list = ?2 AND position = ?3")
    .map_err(|error| error.to_string())?;
  let mut delete_index = if has_history_index {
    Some(
      wish
        .prepare("DELETE FROM wish_history_index WHERE list = ?1 AND sequence = ?2")
        .map_err(|error| error.to_string())?,
    )
  } else {
    None
  };

  for (event_list_id, event_list_name) in event_lists {
    let mut updates: Vec<(i64, Vec<u8>)> = Vec::new();
    let mut retired_positions: HashSet<u64> = HashSet::new();
    {
      let mut query = wish
        .prepare("SELECT position, value FROM wish_items WHERE list = ?1 AND length(value) > 0")
        .map_err(|error| error.to_string())?;
      let mut rows = query.query([event_list_id]).map_err(|error| error.to_string())?;
      while let Some(row) = rows.next().map_err(|error| error.to_string())? {
        let position = row.get::<_, i64>(0).map_err(|error| error.to_string())?;
        let bytes = row
          .get_ref(1)
          .map_err(|error| error.to_string())?
          .as_bytes()
          .map_err(|error| error.to_string())?;
        match transform_event(bytes)? {
          EventAction::Keep => {}
          EventAction::Replace(encoded) => updates.push((position, encoded)),
          EventAction::Retire => {
            if position >= 0 {
              retired_positions.insert(position as u64);
              updates.push((position, Vec::new()));
            }
          }
        }
      }
    }

    for (position, encoded) in updates {
      update_item
        .execute(params![encoded.as_slice(), event_list_id, position])
        .map_err(|error| error.to_string())?;
    }

    if !retired_positions.is_empty()
      && let Some(prefix) = event_list_name.strip_suffix("/events")
    {
      let history_name = format!("{prefix}/history");
      let history_list_id: Option<i64> = wish
        .query_row("SELECT id FROM wish_list_keys WHERE name = ?1", [&history_name], |row| {
          row.get(0)
        })
        .optional()
        .map_err(|error| error.to_string())?;
      if let Some(history_list_id) = history_list_id {
        let mut retired_sequences: Vec<i64> = Vec::new();
        {
          let mut query = wish
            .prepare("SELECT position, value FROM wish_items WHERE list = ?1 AND length(value) > 0")
            .map_err(|error| error.to_string())?;
          let mut rows = query.query([history_list_id]).map_err(|error| error.to_string())?;
          while let Some(row) = rows.next().map_err(|error| error.to_string())? {
            let position = row.get::<_, i64>(0).map_err(|error| error.to_string())?;
            let bytes = row
              .get_ref(1)
              .map_err(|error| error.to_string())?
              .as_bytes()
              .map_err(|error| error.to_string())?;
            if !contains_bytes(bytes, b"\"Event\":") {
              continue;
            }
            let record: Value = serde_json::from_slice(bytes).map_err(|error| error.to_string())?;
            if let Some(event_pos) =
              record.get("item").and_then(|item| item.get("Event")).and_then(Value::as_u64)
              && retired_positions.contains(&event_pos)
            {
              retired_sequences.push(position);
            }
          }
        }
        for sequence in retired_sequences {
          update_item
            .execute(params![&[] as &[u8], history_list_id, sequence])
            .map_err(|error| error.to_string())?;
          if let Some(stmt) = delete_index.as_mut() {
            stmt.execute(params![history_list_id, sequence]).map_err(|error| error.to_string())?;
          }
        }
      }
    }
  }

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

  for entry_list_id in entry_lists {
    let mut updates: Vec<(i64, Vec<u8>)> = Vec::new();
    {
      let mut query = wish
        .prepare("SELECT position, value FROM wish_items WHERE list = ?1 AND length(value) > 0")
        .map_err(|error| error.to_string())?;
      let mut rows = query.query([entry_list_id]).map_err(|error| error.to_string())?;
      while let Some(row) = rows.next().map_err(|error| error.to_string())? {
        let position = row.get::<_, i64>(0).map_err(|error| error.to_string())?;
        let bytes = row
          .get_ref(1)
          .map_err(|error| error.to_string())?
          .as_bytes()
          .map_err(|error| error.to_string())?;
        if let Some(encoded) = transform_entry(bytes)? {
          updates.push((position, encoded));
        }
      }
    }
    for (position, encoded) in updates {
      update_item
        .execute(params![encoded.as_slice(), entry_list_id, position])
        .map_err(|error| error.to_string())?;
    }
  }

  Ok(())
}
