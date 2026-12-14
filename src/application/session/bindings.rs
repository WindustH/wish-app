//! Correlate a live chat operation with authenticated inputs the engine has
//! actually consumed. Delivery's claim and a successful POST aren't consumption.
use super::SessionSlot;
use crate::{
  application::runtime_access::{self, Caller},
  session::InputMode,
  task::RunSteers,
};
use serde_json::{Value, json};
use std::{
  collections::VecDeque,
  sync::{Arc, RwLock},
};
use uuid::Uuid;

// Keep process environments bounded even when many applications share a session.
const PER_CALLER: usize = 128;
const TOTAL: usize = 512;
#[derive(Default)]
pub(super) struct Bindings {
  queued: Option<(String, Uuid)>,
  steers: VecDeque<(String, Uuid)>,
  shell: Arc<RwLock<Option<RunSteers>>>,
}
impl Bindings {
  pub(super) fn new(shell: Arc<RwLock<Option<RunSteers>>>) -> Self {
    Self { shell, ..Self::default() }
  }
  pub(super) fn clear(&mut self) {
    self.queued = None;
    self.steers.clear();
    *self.shell.write().unwrap() = None;
  }
  fn insert(&mut self, scope: String, id: Uuid) {
    if self.steers.iter().filter(|(who, _)| who == &scope).count() >= PER_CALLER {
      if let Some(at) = self.steers.iter().position(|(who, _)| who == &scope) {
        self.steers.remove(at);
      }
    } else if self.steers.len() >= TOTAL {
      self.steers.pop_front();
    }
    self.steers.push_back((scope, id));
  }
}
impl SessionSlot {
  /// Lock order everywhere: operation control, bindings, spawn snapshot.
  /// Disk reads are outside those locks. A cancelled operation has no authority.
  pub(in crate::application) fn run_view(&self, caller: Option<&Caller>) -> Value {
    let guard = self.control.lock().unwrap();
    let mut run = guard.as_ref().filter(|c| !c.is_cancelled()).and_then(|c| c.run);
    let Some(caller) = caller else {
      return json!({"run":run});
    };
    let bindings = self.bindings.lock().unwrap();
    if let Some(run) = run.as_mut() {
      run.input_request_id = run.input_request_id.filter(|id| {
        bindings.queued.as_ref().is_some_and(|(who, claimed)| who == &caller.scope && claimed == id)
      });
    }
    let mut result = json!({"run":run});
    if caller.steer {
      result["steer"] = json!(true);
      if run.is_some() {
        let ids: Vec<_> = bindings
          .steers
          .iter()
          .filter_map(|(who, id)| (who == &caller.scope).then_some(*id))
          .collect();
        result["steer_request_ids"] = json!(ids);
      }
    }
    result
  }
  pub(super) fn observe_inputs(&self, start: u64, end: u64) {
    let Some(expected) = self.current_run() else { return };
    let queue = self.reader.get_message_queue();
    let mut at = start;
    let mut found = Vec::new();
    // The log can have moved deferred entries out of this interval. Read only
    // committed positions, and do not truncate the interval before filtering it.
    while at < end {
      let Ok(page) = queue.read_page(at, (end - at).min(128) as usize) else { return };
      if page.end <= at {
        return;
      }
      at = page.end;
      for id in page.items {
        let Ok(Some(entry)) = self.reader.get_entry(*id) else { continue };
        if let Some(mode) = entry.input_mode
          && let Some((scope, id)) = runtime_access::verified(&self.sender, &entry)
        {
          found.push((mode, scope, id));
        }
      }
    }
    if found.is_empty() {
      return;
    }
    let guard = self.control.lock().unwrap();
    if guard
      .as_ref()
      .filter(|c| !c.is_cancelled())
      .and_then(|c| c.run)
      .is_none_or(|r| r.run_id != expected.run_id)
    {
      return;
    }
    let mut bindings = self.bindings.lock().unwrap();
    for (mode, scope, id) in found {
      match mode {
        InputMode::Steer => bindings.insert(scope, id),
        InputMode::Queue if Some(id) == expected.input_request_id => {
          bindings.queued = Some((scope, id))
        }
        InputMode::Queue => {}
      }
    }
    if !bindings.steers.is_empty() {
      let ids = bindings.steers.iter().map(|(_, id)| id.to_string()).collect::<Vec<_>>().join(",");
      *bindings.shell.write().unwrap() = Some(RunSteers { run_id: expected.run_id, ids });
    }
  }
}
