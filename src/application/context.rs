//! Host policy for model-authored context views. No worker can supply a role,
//! provider, storage key, raw message or authority to publish a generation.
pub(super) mod budget;
mod edit;
mod history;
mod state;
use super::{session::SessionSlot, session_model::SessionModel};
use crate::{
  executor::{ExecutionControl, model::ModelCaller},
  protocol::{
    ContentBlock, Message, Tool, UpstreamCompactionRequest, model_use::tool::tool_result_text,
  },
  session::{
    ContextSnapshot, TokenEstimator,
    statistics::{ModelCallPurpose, ModelCallStatus},
  },
};
pub(crate) use edit::Edits;
use edit::{Plan, View};
use serde_json::{Value, json};
use state::Memory;
use std::{collections::HashMap, sync::Arc};

pub(crate) fn specification() -> Tool {
  Tool {
    name: "context".into(),
    description: include_str!("context/api.txt").into(),
    input_schema: json!({"type":"object","properties":{"code":{"type":"string","x-preserve-whitespace":true},"timeout":{"type":"number","exclusiveMinimum":0,"maximum":60}},"required":["code"],"additionalProperties":false}),
  }
}
fn err(e: impl std::fmt::Display) -> String {
  e.to_string()
}

/// Application-level protection in addition to Core's fixed-prefix and replay checks.
fn protected(messages: &[Message]) -> usize {
  messages
    .iter()
    .rposition(|m| {
      let Message::User { metadata, .. } = m else { return false };
      metadata.get("tool_call_id").is_none()
        && !matches!(
          metadata["source"].as_str(),
          Some("background_tool_finished" | "background_execution_finished")
        )
    })
    .unwrap_or(messages.len())
}
fn description(id: i64, unit: i64, message: &Message, locked: bool) -> Value {
  let role = match message {
    Message::System { .. } => "system",
    Message::Developer { .. } => "developer",
    Message::User { .. } => "user",
    Message::Assistant { .. } => "assistant",
    Message::Reasoning { .. } => "reasoning",
    Message::UpstreamCompaction { .. } => "compaction",
    Message::ToolUse { .. } => "tool_call",
    Message::ToolResult { .. } => "tool_result",
  };
  let mut row = json!({"id":id,"unitId":unit,"role":role,"tokens":TokenEstimator::default().estimate_message(message),"fixed":message.is_fixed_instruction(),"locked":locked});
  if let Message::ToolUse { name, call_id, .. } | Message::ToolResult { name, call_id, .. } =
    message
  {
    row["tool"] = json!(name);
    row["callId"] = json!(call_id);
  }
  row
}
/// Expose visible text only. Never serialize internal metadata, private instructions,
/// reasoning, encrypted compaction payloads, or image and media bytes to the worker.
fn detail(message: &Message) -> Value {
  let mut text = String::new();
  match message {
    Message::User { content, .. } | Message::Assistant { content, .. } => {
      for block in content {
        match block {
          ContentBlock::Text { text: t } => text.push_str(t),
          ContentBlock::Image { .. } | ContentBlock::ImageRef { .. } => text.push_str("[image]"),
          _ => text.push_str("[media]"),
        }
      }
    }
    Message::ToolUse { arguments, .. } => {
      return json!({"arguments":arguments,"text":arguments.to_string()});
    }
    Message::ToolResult { content, .. } => text = tool_result_text(content),
    _ => {}
  }
  json!({"text":text})
}

pub(crate) struct Workspace {
  base: ContextSnapshot,
  positions: HashMap<i64, usize>,
  rows: Vec<Value>,
  capability: Value,
  memory: Memory,
  history: history::History,
  model: SessionModel,
  // Negative keys are strictly local to this one worker. This is the only
  // source of inline messages accepted by the publisher.
  inline: Vec<Message>,
  pending: Option<View>,
  used_count: bool,
  used_compact: bool,
  compact_end: usize,
  replacement: Option<(usize, Vec<i64>)>,
  checks: usize,
}
impl Workspace {
  pub(crate) async fn open(slot: Arc<SessionSlot>) -> Result<Self, String> {
    tokio::task::spawn_blocking(move || Self::capture(&slot)).await.map_err(err)?
  }
  fn capture(slot: &SessionSlot) -> Result<Self, String> {
    let descriptor = slot.get_descriptor();
    let app = slot.app.upgrade().ok_or("server closed")?;
    let provider = app.get_provider(&descriptor.provider).map_err(err)?;
    let base = slot.sender.snapshot().map_err(err)?;
    if base.entries().len() > 32000 {
      return Err("context directory exceeds 32000 entries".into());
    }
    let model = slot.make_model(provider.clone()).without_observer();
    let memory = Memory::load(slot)?;
    let cuts = base.context().replay_boundaries().map_err(err)?;
    let last = protected(base.messages());
    let mut positions = HashMap::new();
    let mut compact_end = base.entries().len();
    let mut rows = Vec::with_capacity(base.entries().len());
    for pair in cuts.windows(2) {
      let unit = base.entries()[pair[0]].0 as i64;
      let start = pair[0];
      let protected_unit =
        matches!(base.messages()[start], Message::System { .. } | Message::Developer { .. })
          || (start..pair[1]).contains(&last)
          || pair[1] == base.entries().len();
      // Explicit upstream compaction may cover an old encrypted block; an
      // ordinary edit must retain it unless explicitly reviewed for removal.
      if protected_unit && start >= base.fixed_prefix_len() {
        compact_end = compact_end.min(start);
      }
      let locked =
        protected_unit || matches!(base.messages()[start], Message::UpstreamCompaction { .. });
      for i in pair[0]..pair[1] {
        let id = base.entries()[i].0 as i64;
        positions.insert(id, i);
        let mut row = description(id, unit, &base.messages()[i], locked);
        row["generation"] = base.generation().0.into();
        rows.push(row);
      }
    }
    let calls = slot.reader.get_model_calls();
    let mut previous = Value::Null;
    let n = calls.len().map_err(err)?;
    for i in (n.saturating_sub(64)..n).rev() {
      if let Some(call) = calls.get(i).map_err(err)?
        && call.purpose == ModelCallPurpose::Conversation
        && call.status == ModelCallStatus::Completed
      {
        previous = json!({"inputTokens":call.usage.input_tokens,"cachedInputTokens":call.usage.cached_input_tokens,"cacheWriteTokens":call.usage.cache_write_input_tokens});
        break;
      }
    }
    let budget = budget::Budget::read(
      &slot.reader,
      &provider,
      &base.projection().settings.model,
      base.generation(),
    );
    let capability = json!({
        "budget":budget,
        "upstreamCompaction":model.supports_upstream_compaction(),
        "upstreamTokenCount":provider.client.get_token_count_protocol().is_some(),
        "incremental":model.incremental_protocol(base.projection().settings.stream).is_some(),
        "generation":base.generation().0,"previousUsage":previous,
        "lastEdit":slot.tools.context.last(),"fixedPrefixLength":base.fixed_prefix_len()});
    Ok(Self {
      base,
      positions,
      rows,
      capability,
      memory,
      history: Default::default(),
      model,
      inline: vec![],
      pending: None,
      used_count: false,
      used_compact: false,
      compact_end,
      replacement: None,
      checks: 0,
    })
  }
  fn insert(&mut self, message: Message) -> Result<Value, String> {
    if self.inline.len() >= 64 {
      return Err("inline item limit exceeded".into());
    }
    let id = -(self.inline.len() as i64) - 1;
    let row = description(id, id, &message, false);
    self.inline.push(message);
    Ok(row)
  }
  pub(crate) async fn request(
    &mut self,
    a: &Value,
    slot: &Arc<SessionSlot>,
  ) -> Result<Value, String> {
    match a[0].as_str().ok_or("missing context operation")? {
      "open" => Ok(
        json!({"capabilities":self.capability,"rows":self.rows,"state":self.memory.data(),"anchors":self.memory.anchors()}),
      ),
      "generation" => {
        let n = a[1]
          .as_u64()
          .filter(|n| *n <= 9_007_199_254_740_991)
          .ok_or("invalid generation number")?;
        if n == self.base.generation().0 as u64 {
          return Ok(Value::Array(self.rows.clone()));
        }
        self.history.open(slot, n).await
      }
      "detail" => {
        let id = a[1].as_i64().ok_or("invalid id")?;
        if let Some(&pos) = self.positions.get(&id) {
          return Ok(detail(&self.base.messages()[pos]));
        }
        if let Some(m) = edit::inline(&self.inline, id) {
          return Ok(detail(m));
        }
        self.memory.historical_detail(slot, id, &self.history).await
      }
      "save" => self.memory.stage(&a[1], &self.rows, &self.positions, &self.history),
      "note" => {
        let text = a[1]
          .as_str()
          .filter(|t| !t.trim().is_empty() && t.len() <= 16384)
          .ok_or("note requires 1–16384 UTF-8 bytes")?;
        self.insert(Message::Assistant {
          phase: None,
          metadata: json!({"source":"wish_context_note"}),
          content: vec![ContentBlock::Text { text: format!("[Assistant working note]\n{text}") }],
        })
      }
      op @ ("validate" | "commit" | "count" | "compact") => {
        self.checks += 1;
        if self.checks > 16 {
          return Err("context validation limit exceeded".into());
        }
        let ids: Vec<i64> = serde_json::from_value(a[1].clone()).map_err(err)?;
        if op == "compact" {
          return self.compact(ids).await;
        }
        let publish = op != "count";
        if ids.len() > 32000 {
          return Err("context directory exceeds 32000 entries".into());
        }
        let historical = self.history.resolve(slot, &ids, &self.positions, &self.memory).await?;
        let dropped: Vec<i64> = serde_json::from_value(a[2].clone()).map_err(err)?;
        let view = View::new(self, historical, &ids, publish, &dropped)?;
        let candidate = view.build(&self.base, self.base.entries().len())?;
        let request = candidate.request();
        self.model.validate_request(&request).await.map_err(|_| "provider rejects this context")?;
        if op == "count" {
          if std::mem::replace(&mut self.used_count, true) {
            return Err("one upstream count per invocation".into());
          }
          let count = self
            .model
            .count_tokens(&request)
            .await
            .map_err(|_| "upstream count failed")?
            .ok_or("upstream counting unavailable")?;
          return Ok(json!(count.input_tokens));
        }
        let unchanged = self.base.entries().iter().map(|id| id.0 as i64).eq(ids);
        if op == "commit" && !unchanged {
          if self.pending.is_some() {
            return Err("only one edit per invocation".into());
          }
          self.pending = Some(view);
        }
        Ok(
          json!({"valid":true,"changed":!unchanged,"staged":op=="commit"&&!unchanged,"estimatedRequestTokens":candidate.estimate(TokenEstimator::default())}),
        )
      }
      _ => Err("not a context operation".into()),
    }
  }
  async fn compact(&mut self, ids: Vec<i64>) -> Result<Value, String> {
    if !self.model.supports_upstream_compaction() {
      return Err("upstream compaction unavailable".into());
    }
    if ids.len() > self.rows.len()
      || !self.base.entries()[..ids.len()].iter().map(|id| id.0 as i64).eq(ids.iter().copied())
    {
      return Err("compact expects an unchanged active prefix".into());
    }
    let fixed = self.base.fixed_prefix_len();
    let end = self.compact_end.min(ids.len());
    if end <= fixed {
      return Err("no completed prefix before the protected tail".into());
    }
    let prefix = self.base.slice(0..end).map_err(err)?;
    prefix.validate().map_err(|_| "split replay unit")?;
    let request = prefix.request();
    self.model.validate_request(&request).await.map_err(|_| "provider rejects this prefix")?;
    if std::mem::replace(&mut self.used_compact, true) {
      return Err("one upstream compaction per invocation".into());
    }
    let input = UpstreamCompactionRequest {
      model: request.model,
      conversation: request.conversation,
      tools: request.tools,
      tool_choice: request.tool_choice,
      reasoning: request.reasoning,
      cache: request.cache,
    };
    let response =
      self.model.compact_upstream(&input).await.map_err(|_| "upstream compaction failed")?;
    let mut items = vec![];
    for m in response.conversation {
      if matches!(m, Message::UpstreamCompaction { .. }) {
        items.push(self.insert(m)?);
      }
    }
    if items.is_empty() {
      return Err("no opaque compaction returned".into());
    }
    self.replacement = Some((end, items.iter().map(|row| row["id"].as_i64().unwrap()).collect()));
    Ok(json!({"start":fixed,"end":end,"items":items,"usage":response.usage}))
  }
  pub(crate) fn finish(
    self,
    slot: &Arc<SessionSlot>,
    control: &ExecutionControl,
    call_id: &str,
  ) -> Result<(), String> {
    let run = control.run.ok_or("context requires an active conversation")?.run_id;
    if slot.current_run().is_none_or(|s| s.run_id != run) || control.is_cancelled() {
      return Err("stale conversation".into());
    }
    let plan = self.pending.map(|view| Plan::new(run, call_id, self.base, view));
    slot.tools.context.stage(slot, plan, self.memory)
  }
}
