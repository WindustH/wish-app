//! Coalesced current-turn preview. No token/chunk log, and no disk persistence.
use crate::client::{RetryPhase, RetryStatus};
use crate::{protocol::StreamEvent, session::SessionEvent};
use serde_json::{Value, json};
use std::collections::HashMap;

#[derive(Default)]
pub(super) struct LivePreview {
  pub revision: u64,
  events: Vec<Value>,
  checkpoint: Option<(u64, Vec<Value>, HashMap<String, usize>)>,
  positions: HashMap<String, usize>,
  retries: HashMap<String, RetryStatus>,
  tools: Vec<Value>,
}
impl LivePreview {
  pub fn snapshot(&self, data: Value) -> Value {
    let checkpoint = self
      .checkpoint
      .as_ref()
      .map(|(revision, events, _)| json!({"revision":revision, "events":events}));
    let events: Vec<_> = self.events.iter().chain(&self.tools).collect();
    json!({"type":"snapshot", "data":data, "revision":self.revision, "live_events":events,
      "stream_checkpoint":checkpoint,
      "retries":self.retries.values().collect::<Vec<_>>(), "server_time":crate::utils::time::Timestamp::now().0})
  }
  pub fn observe_retry(&mut self, status: &RetryStatus) {
    self.revision += 1;
    if status.phase == RetryPhase::Finished {
      self.retries.remove(&status.request_id);
    } else {
      self.retries.insert(status.request_id.clone(), status.clone());
    }
  }
  fn clear(&mut self) {
    self.checkpoint = None;
    self.events.clear();
    self.tools.clear();
    self.positions.clear();
  }
  pub fn observe(&mut self, event: &SessionEvent) {
    self.revision += 1;
    match event {
      SessionEvent::TurnStarted { .. } => {
        self.clear();
        self.events.push(json!(event));
      }
      SessionEvent::ResponseAccepted { .. }
      | SessionEvent::ResponseInterrupted(_)
      | SessionEvent::Finished(_) => self.clear(),
      SessionEvent::ToolStarted(call) => self.tools.push(tool_started(call)),
      SessionEvent::ToolFinished { call, .. } => {
        self.tools.retain(|item| item["ToolStarted"]["call_id"] != call.call_id);
      }
      SessionEvent::ModelStream(stream) => {
        match stream {
          StreamEvent::Checkpoint { revision } => {
            self.checkpoint = Some((*revision, self.events.clone(), self.positions.clone()));
            return;
          }
          StreamEvent::Rewind { revision } => {
            if let Some((saved, events, positions)) = &self.checkpoint
              && saved == revision
            {
              self.events = events.clone();
              self.positions = positions.clone();
            }
            return;
          }
          StreamEvent::Recovering { .. } => {
            let key = "recovery".to_owned();
            if let Some(position) = self.positions.get(&key) {
              self.events[*position] = json!(event);
            } else {
              self.positions.insert(key, self.events.len());
              self.events.push(json!(event));
            }
            return;
          }
          _ => {}
        }
        let (kind, index, field, fragment) = match stream {
          StreamEvent::TextDelta { index, delta } => ("TextDelta", *index, "delta", delta),
          StreamEvent::ReasoningDelta { index, delta } => {
            ("ReasoningDelta", *index, "delta", delta)
          }
          StreamEvent::ReasoningDisplayDelta { index, delta } => {
            ("ReasoningDisplayDelta", *index, "delta", delta)
          }
          StreamEvent::ToolUseDelta { index, arguments, .. } => {
            ("ToolUseDelta", *index, "arguments", arguments)
          }
          StreamEvent::Usage(_) => {
            let value = json!(event);
            if let Some(position) = self.positions.get("usage") {
              self.events[*position] = value;
            } else {
              self.positions.insert("usage".into(), self.events.len());
              self.events.push(value);
            }
            return;
          }
          _ => return,
        };
        if let Some(position) = self.positions.remove("recovery") {
          self.events.remove(position);
          for index in self.positions.values_mut() {
            if *index > position {
              *index -= 1;
            }
          }
        }
        let key = format!("{kind}:{index}");
        if let Some(position) = self.positions.get(&key) {
          let value = &mut self.events[*position]["ModelStream"][kind];
          // Move the string out instead of copying the whole accumulated prefix per chunk.
          let mut text = match value[field].take() {
            Value::String(text) => text,
            _ => String::new(),
          };
          text.push_str(fragment);
          value[field] = json!(text);
          if let StreamEvent::ToolUseDelta { name, call_id, .. } = stream {
            if name.is_some() {
              value["name"] = json!(name);
            }
            if call_id.is_some() {
              value["call_id"] = json!(call_id);
            }
          }
        } else {
          self.positions.insert(key, self.events.len());
          self.events.push(json!(event));
        }
      }
      _ => {}
    }
  }
}

/// Send short display fields without copying command bodies, media or full tool arguments.
pub(super) fn tool_started(call: &crate::session::ToolCall) -> Value {
  let mut fields = serde_json::Map::new();
  for key in ["query", "url", "path", "model"] {
    if let Some(text) = call.arguments.get(key).and_then(Value::as_str) {
      fields.insert(key.into(), Value::String(text.chars().take(160).collect()));
    }
  }
  json!({"ToolStarted":{"call_id":call.call_id,"name":call.name,"arguments":fields}})
}

impl super::SessionSlot {
  /// Only explicit display fields from the actual admitted call, never a dump
  /// of arguments, replay metadata or generated media.
  pub(super) fn preview_instruction(&self, call: &crate::session::ToolCall) {
    let args = &call.arguments;
    let field = match call.name.as_str() {
      "shell" | "shell_edit" | "shell_start" => "command",
      "script" | "context" => "code",
      "perceive" | "view_image" => "path",
      _ => return,
    };
    if let Some(text) = args[field].as_str() {
      let mut head: String = text.chars().take(320).collect();
      if head.len() < text.len() {
        head.push('…');
      }
      self.update_preview(call, "instruction", head);
    }
  }
  pub(super) fn preview_output(&self, call: &crate::session::ToolCall, text: String) {
    // Retain the newest Unicode scalars, even for one long unterminated line.
    let tail = match text.char_indices().rev().nth(479) {
      Some((index, _)) if index > 0 => format!("…{}", &text[index..]),
      _ => text,
    };
    self.update_preview(call, "output", tail);
  }
  fn update_preview(&self, call: &crate::session::ToolCall, field: &str, value: String) {
    let mut live = self.live.lock().unwrap();
    let Some(event) = live.tools.iter_mut().find(|item| {
      item["ToolStarted"]["call_id"] == call.call_id && item["ToolStarted"]["name"] == call.name
    }) else {
      return;
    };
    // A reconnect gets the same latest preview in ToolStarted. Only the
    // changed field travels to current viewers; nothing enters history.
    let saved = &mut event["ToolStarted"]["preview"][field];
    if *saved == value {
      return;
    }
    *saved = json!(value);
    live.revision += 1;
    let _ = self.events.send(json!({
      "type":"session_event", "revision":live.revision,
      "event":{"ToolPreview":{"call_id":call.call_id, (field):value}}
    }));
  }
}
