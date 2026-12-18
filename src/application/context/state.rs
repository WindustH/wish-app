//! Only the host issues entry references. A JSON marker may select a previously
//! granted entry, never manufacture read authority for an arbitrary history ID.
use super::{SessionSlot, detail, err};
use crate::session::EntryId;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap};

#[derive(Serialize, Deserialize, PartialEq)]
struct Saved {
  data: Value,
  // Directory metadata only: no message bodies, credentials or opaque model output.
  anchors: BTreeMap<i64, Value>,
}
pub(super) struct Memory {
  version: i64,
  saved: Saved,
  staged: Option<Saved>,
}
impl Memory {
  pub(super) fn load(slot: &SessionSlot) -> Result<Self, String> {
    let (version, raw) = slot.management.context_state(&slot.get_descriptor().id).map_err(err)?;
    let saved = if version == 0 {
      Saved { data: json!({}), anchors: BTreeMap::new() }
    } else {
      serde_json::from_str(&raw).map_err(err)?
    };
    Ok(Self { version, saved, staged: None })
  }
  pub(super) fn data(&self) -> &Value {
    &self.saved.data
  }
  pub(super) fn anchors(&self) -> Vec<&Value> {
    self.saved.anchors.values().collect()
  }
  pub(super) fn source(&self, id: i64) -> Option<u64> {
    self.saved.anchors.get(&id)?["generation"].as_u64()
  }
  pub(super) async fn historical_detail(
    &self,
    slot: &SessionSlot,
    id: i64,
    history: &super::history::History,
  ) -> Result<Value, String> {
    if (!self.saved.anchors.contains_key(&id) && history.row(id).is_none())
      || !slot.get_descriptor().tools.history_search
    {
      return Err("inactive entry: a saved anchor and History permission are required".into());
    }
    let reader = slot.reader.clone();
    tokio::task::spawn_blocking(move || {
      let entry =
        reader.get_entry(EntryId(id as usize)).map_err(err)?.ok_or("anchor no longer available")?;
      Ok(detail(&entry.message))
    })
    .await
    .map_err(err)?
  }
  pub(super) fn stage(
    &mut self,
    data: &Value,
    rows: &[Value],
    positions: &HashMap<i64, usize>,
    history: &super::history::History,
  ) -> Result<Value, String> {
    if !data.is_object() || data.to_string().len() > 256 << 10 {
      return Err("state must be a JSON object up to 256 KiB".into());
    }
    let mut next = Saved { data: data.clone(), anchors: BTreeMap::new() };
    let mut stack = vec![data];
    let mut total = 0;
    while let Some(value) = stack.pop() {
      match value {
        Value::Object(fields) if fields.contains_key("$wishView") => {
          if fields.len() != 1 || std::ptr::eq(value, data) {
            return Err("reserved $wishView key".into());
          }
          let ids = fields["$wishView"].as_array().ok_or("invalid anchor")?;
          total += ids.len();
          if total > 32000 {
            return Err("too many saved references".into());
          }
          for id in ids {
            let id = id.as_i64().ok_or("invalid saved id")?;
            let row = positions
              .get(&id)
              .map(|&i| &rows[i])
              .or_else(|| history.row(id))
              .or_else(|| self.saved.anchors.get(&id))
              .ok_or("only stored entries can be anchored; save notes as strings")?;
            next.anchors.entry(id).or_insert_with(|| row.clone());
          }
        }
        Value::Object(fields) => stack.extend(fields.values()),
        Value::Array(items) => stack.extend(items),
        _ => {}
      }
    }
    self.staged = Some(next);
    Ok(Value::Null)
  }
  pub(super) fn publish(self, slot: &SessionSlot) -> Result<(), String> {
    let next = self.staged.ok_or("missing state frame")?;
    if next == self.saved {
      return Ok(());
    }
    let body = serde_json::to_string(&next).map_err(err)?;
    if body.len() > 2 << 20 {
      return Err("saved anchor directory exceeds 2 MiB".into());
    }
    if !slot
      .management
      .save_context_state(&slot.get_descriptor().id, self.version, &body)
      .map_err(err)?
    {
      return Err("concurrent state update; reread before retrying".into());
    }
    Ok(())
  }
}
