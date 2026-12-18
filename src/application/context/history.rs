//! Only a settled generation in the current session can grant replay references.
//! Keep the directory, not past conversations, alive between broker requests.
use super::{Message, SessionSlot, Value, description, err};
use crate::{
  application::compaction_item,
  protocol::model_use::context::replay_boundaries,
  session::{Entry, EntryId, GenerationStatus, SessionReader},
};
use std::{
  collections::{HashMap, HashSet},
  sync::Arc,
};

#[derive(Default)]
pub(super) struct History {
  loaded: HashSet<u64>,
  rows: HashMap<i64, Value>,
  units: HashMap<i64, Vec<i64>>,
  loaded_entries: usize,
}

fn restricted(m: &Message) -> bool {
  matches!(m, Message::System { .. } | Message::Developer { .. })
    || m.get_metadata()["event_retired"] == true
    || m.get_metadata()["source"] == "event_delivery"
}

impl History {
  pub(super) fn row(&self, id: i64) -> Option<&Value> {
    self.rows.get(&id)
  }
  pub(super) async fn open(&mut self, slot: &SessionSlot, n: u64) -> Result<Value, String> {
    if !slot.get_descriptor().tools.history_search {
      return Err("History permission required".into());
    }
    if self.loaded.len() >= 8 || self.loaded_entries >= 32000 {
      return Err("historical directory limit exceeded".into());
    }
    let reader = slot.reader.clone();
    let limit = 32000 - self.loaded_entries;
    let (rows, units) = tokio::task::spawn_blocking(move || {
      let g = reader
        .get_generations()
        .get(n)
        .map_err(|_| "unknown generation")?
        .ok_or("unknown generation")?;
      if g.status != GenerationStatus::Sealed {
        return Err("expected a sealed generation");
      }
      let page = reader
        .generation_structure(g.id, 0, limit, None, None, false)
        .map_err(|_| "generation unavailable or pruned")?;
      let entries = page.entries.items;
      if page.count != entries.len() as u64 {
        return Err("incomplete or oversized historical directory");
      }
      let cuts = replay_boundaries(entries.iter().map(|e| &e.message))
        .map_err(|_| "invalid historical replay units")?;
      let mut rows = Vec::with_capacity(entries.len());
      let mut units = HashMap::<i64, Vec<i64>>::new();
      for pair in cuts.windows(2) {
        let group = &entries[pair[0]..pair[1]];
        let unit = group[0].id.0 as i64;
        let locked = group.iter().any(|e| restricted(&e.message));
        if !locked {
          units.insert(unit, group.iter().map(|e| e.id.0 as i64).collect());
        }
        for entry in group {
          let mut row = description(entry.id.0 as i64, unit, &entry.message, locked);
          row["generation"] = n.into();
          rows.push(row);
        }
      }
      Ok::<_, &str>((rows, units))
    })
    .await
    .map_err(err)??;
    self.loaded.insert(n);
    self.loaded_entries += rows.len();
    for row in &rows {
      self.rows.entry(row["id"].as_i64().unwrap()).or_insert_with(|| row.clone());
    }
    for (id, unit) in units {
      self.units.entry(id).or_insert(unit);
    }
    Ok(Value::Array(rows))
  }

  // Reopen saved sources in this worker; never trust persisted unit boundaries or JS metadata.
  pub(super) async fn resolve(
    &mut self,
    slot: &SessionSlot,
    ids: &[i64],
    active: &HashMap<i64, usize>,
    memory: &super::Memory,
  ) -> Result<HashMap<i64, Arc<Entry>>, String> {
    let mut selected = Vec::new();
    let mut seen = HashSet::new();
    let mut at = 0;
    while at < ids.len() {
      let id = ids[at];
      if id < 0 || active.contains_key(&id) {
        at += 1;
        continue;
      }
      if !self.rows.contains_key(&id) {
        let n =
          memory.source(id).ok_or("inactive entry: open its source with context.generation(n)")?;
        if !self.loaded.contains(&n) {
          self.open(slot, n).await?;
        }
      }
      let row = self.row(id).ok_or("entry not in historical generation")?;
      if row["locked"] == true {
        return Err("historical instructions or transient events cannot be restored".into());
      }
      let group = self.units.get(&id).ok_or("restore complete historical replay units in order")?;
      if ids.get(at..at + group.len()) != Some(group.as_slice())
        || group.iter().any(|key| active.contains_key(key))
      {
        return Err("restore complete historical replay units in order".into());
      }
      if group.iter().any(|key| !seen.insert(*key)) {
        return Err("duplicate historical entry".into());
      }
      selected.extend_from_slice(group);
      at += group.len();
    }
    if selected.is_empty() {
      return Ok(HashMap::new());
    }
    let descriptor = slot.get_descriptor();
    if !descriptor.tools.history_search {
      return Err("History permission required".into());
    }
    let reader = slot.reader.clone();
    tokio::task::spawn_blocking(move || load(reader, selected, &descriptor.provider))
      .await
      .map_err(err)?
  }
}

fn load(
  reader: SessionReader,
  ids: Vec<i64>,
  provider: &str,
) -> Result<HashMap<i64, Arc<Entry>>, String> {
  let mut result = HashMap::new();
  for id in ids {
    let mut e =
      reader.get_entry(EntryId(id as usize)).map_err(err)?.ok_or("historical entry unavailable")?;
    if restricted(&e.message) {
      return Err("historical instruction".into());
    }
    if matches!(e.message, Message::UpstreamCompaction { .. })
      && !compaction_item::can_read(&e.message, provider)
    {
      return Err("encrypted history belongs to another provider".into());
    }
    // Match Core's read-only provenance recovery for older stored reasoning.
    if matches!(e.message, Message::Reasoning { source_model: None, .. })
      && let Some(call_id) = e.model_call_id
      && let Some(call) = reader.get_model_calls().get(call_id.0).map_err(err)?
      && let Message::Reasoning { source_model, .. } = &mut Arc::make_mut(&mut e).message
    {
      *source_model = Some(call.model.clone());
    }
    result.insert(id, e);
  }
  Ok(result)
}
