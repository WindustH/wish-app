//! A tool sees a read-only snapshot. Rebuild from fresh immutable entries after
//! the whole tool batch is durable, retaining the complete unseen suffix.
use super::{
  ContextSnapshot, ExecutionControl, HashMap, Memory, Message, ModelCaller, SessionSlot, Value,
  err, json,
};
use crate::session::{CommitMode, Context, Session, SessionError};
use std::{collections::HashSet, sync::Mutex};
use uuid::Uuid;

pub(super) fn inline(items: &[Message], id: i64) -> Option<&Message> {
  if id >= 0 {
    return None;
  }
  items.get((id.unsigned_abs() - 1) as usize)
}
enum Part {
  Original(usize),
  New(Box<Message>),
}
pub(super) struct View(Vec<Part>);
impl View {
  pub(super) fn new(
    base: &ContextSnapshot,
    positions: &HashMap<i64, usize>,
    items: &[Message],
    rows: &[Value],
    ids: &[i64],
    publish: bool,
  ) -> Result<Self, String> {
    if ids.len() > rows.len() + items.len() {
      return Err("too many entries".into());
    }
    let mut seen = HashSet::new();
    let mut parts = Vec::new();
    let mut previous = None;
    for &id in ids {
      if !seen.insert(id) {
        return Err("duplicate entry".into());
      }
      if let Some(&pos) = positions.get(&id) {
        if previous.is_some_and(|p| p >= pos) {
          return Err("preserve original entry order".into());
        }
        previous = Some(pos);
        parts.push(Part::Original(pos));
      } else {
        let message = inline(items, id).ok_or("not an active entry; old anchors are read-only")?;
        parts.push(Part::New(Box::new(message.clone())));
      }
    }
    if publish {
      for (pos, id) in base.entries().iter().enumerate() {
        let key = id.0 as i64;
        if rows[pos]["locked"] == true && !seen.contains(&key) {
          return Err(format!("protected unit includes entry {key}"));
        }
        if pos < base.fixed_prefix_len() && ids.get(pos) != Some(&key) {
          return Err("fixed prefix cannot move".into());
        }
      }
      // In-flight model output is absent from this snapshot. Do not insert
      // anything between the last captured unit and its outstanding calls.
      if ids.last().copied() != base.entries().last().map(|id| id.0 as i64) {
        return Err("keep the current turn last; insert notes before it".into());
      }
    }
    Ok(Self(parts))
  }
  pub(super) fn build(&self, base: &ContextSnapshot, end: usize) -> Result<Context, String> {
    let mut candidate = base.slice(0..0).map_err(err)?;
    for part in &self.0 {
      match part {
        Part::Original(i) => {
          candidate.extend(*i..i + 1).map_err(err)?;
        }
        Part::New(m) => {
          candidate.push((**m).clone());
        }
      }
    }
    if end < base.entries().len() {
      candidate.extend(end..base.entries().len()).map_err(err)?;
    }
    candidate.validate().map_err(|_| "invalid replay boundary: keep complete units together")?;
    Ok(candidate)
  }
}

pub(super) struct Plan {
  run: Uuid,
  call: String,
  generation: crate::session::GenerationId,
  entries: Vec<crate::session::EntryId>,
  view: View,
}
impl Plan {
  pub(super) fn new(run: Uuid, call: &str, base: ContextSnapshot, view: View) -> Self {
    Self {
      run,
      call: call.into(),
      generation: base.generation(),
      entries: base.entries().to_vec(),
      view,
    }
  }
}
#[derive(Default)]
pub(crate) struct Edits {
  pending: Mutex<Option<Plan>>,
  last: Mutex<Option<Value>>,
}
impl Edits {
  pub(crate) fn discard(&self) {
    self.pending.lock().unwrap().take();
  }
  pub(super) fn last(&self) -> Option<Value> {
    self.last.lock().unwrap().clone()
  }
  pub(super) fn stage(
    &self,
    slot: &SessionSlot,
    plan: Option<Plan>,
    memory: Memory,
  ) -> Result<(), String> {
    let mut pending = self.pending.lock().unwrap();
    if plan.is_some() && pending.is_some() {
      return Err("another edit already staged in this batch".into());
    }
    memory.publish(slot)?;
    if plan.is_some() {
      *pending = plan;
    }
    Ok(())
  }
  pub(crate) async fn apply(
    &self,
    slot: &SessionSlot,
    session: &mut Session,
    model: &impl ModelCaller,
    control: &ExecutionControl,
  ) -> Result<bool, SessionError> {
    let Some(plan) = self.pending.lock().unwrap().take() else { return Ok(false) };
    let status = match self.publish(&plan, slot, session, model, control).await {
      Ok(generation) => {
        json!({"type":"context_edit","call":plan.call,"status":"applied","generation":generation})
      }
      Err(reason) => {
        json!({"type":"context_edit","call":plan.call,"status":"rejected","reason":reason})
      }
    };
    let changed = status["status"] == "applied";
    *self.last.lock().unwrap() = Some(status.clone());
    slot.sender.record_application_event(status)?;
    Ok(changed)
  }
  async fn publish(
    &self,
    plan: &Plan,
    slot: &SessionSlot,
    session: &mut Session,
    model: &impl ModelCaller,
    control: &ExecutionControl,
  ) -> Result<usize, &'static str> {
    let d = slot.get_descriptor();
    if control.run.is_none_or(|r| r.run_id != plan.run)
      || control.is_cancelled()
      || !d.tools.context
      || d.pending_selection.is_some()
    {
      return Err("run or model changed");
    }
    let base = session.snapshot().map_err(|_| "snapshot unavailable")?;
    let end = plan.entries.len();
    if base.generation() != plan.generation || !base.entries().starts_with(&plan.entries) {
      return Err("stale context");
    }
    if !base.messages()[end..].iter().any(|message| {
      matches!(message, Message::ToolResult { name, call_id, .. }
        if name == "context" && call_id == &plan.call)
    }) {
      return Err("unsettled context tool");
    }
    let mut candidate = plan.view.build(&base, end).map_err(|_| "invalid replay unit")?;
    model.validate_request(&candidate.request()).await.map_err(|_| "invalid provider replay")?;
    if control.is_cancelled() || slot.get_descriptor().pending_selection.is_some() {
      return Err("cancelled or selection pending");
    }
    if !model.supports_upstream_compaction() && session.get_config().compaction.is_some() {
      candidate.retain_standby_prefix();
    }
    session
      .commit_context(candidate, CommitMode::Exact)
      .map(|id| id.0)
      .map_err(|_| "stale or invalid context")
  }
}
