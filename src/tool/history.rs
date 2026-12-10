//! `history_read` and `history_query`: compact JSON access to durable session history
//! (current session or another session when Sessions is enabled), with relative anchors
//! (`start`, `compaction`, `latest`) and user-message defaults.
use crate::{
  protocol::Tool,
  session::{
    Session, SessionReader, ToolCall, ToolOutcome,
    history::query::{
      ExpandedHistoryRecord, HistoryContent, HistoryCursor, HistoryFilter, HistoryKind,
      HistoryOrder, HistoryPageRequest, MessageType,
    },
  },
  tool::contract::ToolExecutor,
  utils::control::ExecutionControl,
};
use serde::Deserialize;
use serde_json::{Value, json};

/// The history tools, defaulting to the owning session's reader.
#[derive(Clone)]
pub struct HistoryTools {
  reader: SessionReader,
}

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum HistoryAnchor {
  Start,
  Compaction,
  Latest,
}
impl HistoryAnchor {
  fn as_str(self) -> &'static str {
    match self {
      Self::Start => "start",
      Self::Compaction => "compaction",
      Self::Latest => "latest",
    }
  }
}

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Direction {
  Before,
  After,
}

enum Operation {
  Query(QueryArgs),
  Read(ReadArgs),
}

fn default_user_filter() -> HistoryFilter {
  HistoryFilter {
    kind: Some(HistoryKind::Message),
    message_types: vec![MessageType::User],
    ..Default::default()
  }
}

/// `history_read`'s arguments.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ReadArgs {
  #[serde(default)]
  #[allow(dead_code)] // resolved by SessionTools before executing against the target reader
  session: Option<String>,
  #[serde(default)]
  sequence: Option<u64>,
  #[serde(default)]
  anchor: Option<HistoryAnchor>,
  #[serde(default)]
  compaction: Option<i64>,
  #[serde(default)]
  offset: i64,
  #[serde(default)]
  before: usize,
  #[serde(default)]
  after: usize,
}

/// `history_query`'s arguments.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct QueryArgs {
  #[serde(default)]
  #[allow(dead_code)] // resolved by SessionTools before executing against the target reader
  session: Option<String>,
  #[serde(default)]
  anchor: Option<HistoryAnchor>,
  #[serde(default)]
  compaction: Option<i64>,
  #[serde(default)]
  direction: Option<Direction>,
  #[serde(default)]
  limit: Option<usize>,
  #[serde(default)]
  order: Option<HistoryOrder>,
  #[serde(default)]
  cursor: Option<HistoryCursor>,
  #[serde(default)]
  filter: Option<HistoryFilter>,
}

fn filter_schema() -> Value {
  json!({
    "type":"object","additionalProperties":false,"description":"All provided conditions are combined with AND. When omitted, defaults to user messages (message_types=[\"user\"]). Pass {} for all messages and events, or {\"kind\":\"message\"} for all message types.","properties":{
      "kind":{"type":"string","enum":["message","event"]},
      "message_types":{"type":"array","items":{"type":"string","enum":["system","developer","user","assistant","reasoning","tool_use","tool_result","upstream_compaction"]}},
      "event_types":{"type":"array","items":{"type":"string"},"description":"SessionEvent names, e.g. ContextCompacted, Finished or ToolFinished."},
      "origins":{"type":"array","items":{"type":"string","enum":["Imported","Input","Model","Tool","Interrupted","Context","Summary"]}},
      "since":{"type":"integer","minimum":0,"description":"Inclusive history timestamp in Unix milliseconds."},
      "until":{"type":"integer","minimum":0,"description":"Exclusive history timestamp in Unix milliseconds."},
      "generation":{"type":"integer","minimum":0,"description":"Generation at the time the history fact was recorded."},
      "model_call_id":{"type":"integer","minimum":0},"tool_name":{"type":"string"},
      "metadata":{"type":"array","items":{"type":"object","required":["operation","path"],"properties":{
        "operation":{"type":"string","enum":["equals","exists"]},"path":{"type":"string","description":"SQLite JSON path, e.g. $.references."},"value":{"description":"Scalar JSON value for equals."}}}}
    }
  })
}

fn resolve_compaction(compactions: &[u64], selector: Option<i64>) -> Result<u64, String> {
  if compactions.is_empty() {
    return Err("session has no compaction events; use anchor \"latest\" or \"start\"".into());
  }
  let raw = selector.unwrap_or(-1);
  let index = if raw < 0 {
    let resolved = compactions.len() as i64 + raw;
    if resolved < 0 {
      return Err(format!(
        "compaction index {raw} out of range (session has {} compactions)",
        compactions.len()
      ));
    }
    resolved as usize
  } else {
    raw as usize
  };
  compactions.get(index).copied().ok_or_else(|| {
    format!("compaction index {raw} out of range (session has {} compactions)", compactions.len())
  })
}

fn apply_offset(base: u64, offset: i64, end: u64) -> u64 {
  if end == 0 {
    return 0;
  }
  let max = (end - 1) as i128;
  let target = (base as i128).saturating_add(offset as i128).clamp(0, max);
  target as u64
}

fn sanitize_images(value: &mut Value) {
  match value {
    Value::Object(map) => {
      for (key, val) in map.iter_mut() {
        if key == "data_base64" {
          *val = Value::String("[image bytes; use view_image on the attachment file]".into());
        } else {
          sanitize_images(val);
        }
      }
    }
    Value::Array(items) => {
      for item in items {
        sanitize_images(item);
      }
    }
    _ => {}
  }
}

fn compact_expanded(item: ExpandedHistoryRecord) -> Value {
  let seq = item.record.sequence;
  let generation = item.record.generation.0;
  let at = item.record.recorded_at.0;
  match item.content {
    HistoryContent::Message(entry) => {
      let kind_name = MessageType::of(&entry.message).as_str();
      let mut message = serde_json::to_value(&entry.message).unwrap_or(Value::Null);
      sanitize_images(&mut message);
      json!({
        "seq": seq,
        "gen": generation,
        "at": at,
        "kind": "message",
        "type": kind_name,
        "origin": entry.origin.as_str(),
        "message": message,
      })
    }
    HistoryContent::Event(event) => {
      let mut payload = serde_json::to_value(&*event).unwrap_or(Value::Null);
      sanitize_images(&mut payload);
      json!({
        "seq": seq,
        "gen": generation,
        "at": at,
        "kind": "event",
        "type": event.type_name(),
        "event": payload,
      })
    }
  }
}

impl HistoryTools {
  pub fn new(session: &Session) -> Self {
    Self { reader: session.reader().clone() }
  }

  pub fn get_specifications(&self) -> Vec<Tool> {
    vec![
      Tool {
        name: "history_read".into(),
        description: "Read full history messages/events around an absolute sequence or relative anchor (start, compaction, latest), with optional before/after neighbors. Supply optional session (name, ID, or $WISH_SESSION_ID_*) to read another session when Sessions is enabled. Returns compact JSON.".into(),
        input_schema: json!({
          "type": "object", "additionalProperties": false,
          "properties": {
            "session": {"type": "string", "description": "Optional target session name, ID, or $WISH_SESSION_ID_* alias; omit for current session."},
            "sequence": {"type": "integer", "minimum": 0, "description": "Absolute history sequence number to read."},
            "anchor": {"type": "string", "enum": ["start", "compaction", "latest"], "description": "Relative anchor when sequence is omitted."},
            "compaction": {"type": "integer", "description": "Which compaction point when anchor=compaction (-1 = latest, 0 = first)."},
            "offset": {"type": "integer", "default": 0, "description": "Signed offset applied to the resolved anchor or sequence (e.g. -1 with anchor=compaction reads just before cutover)."},
            "before": {"type": "integer", "minimum": 0, "default": 0, "description": "Number of preceding history records to include."},
            "after": {"type": "integer", "minimum": 0, "default": 0, "description": "Number of following history records to include."}
          }
        }),
      },
      Tool {
        name: "history_query".into(),
        description: "Query durable session history as compact tabular JSON {session,anchor,anchor_seq,compaction_seq,compactions,end_seq,columns,items,next}. Defaults to user messages (limit 20) with short previews, anchored before the latest compaction in a compacted current session or at latest otherwise. Use anchor (start/compaction/latest) and direction (before/after) for relative navigation, filter={} for all kinds, or session to inspect another session when Sessions is enabled.".into(),
        input_schema: json!({
          "type": "object", "additionalProperties": false,
          "properties": {
            "session": {"type": "string", "description": "Optional target session name, ID, or $WISH_SESSION_ID_* alias; omit for current session."},
            "anchor": {"type": "string", "enum": ["start", "compaction", "latest"], "description": "Relative starting point (ignored when cursor is set)."},
            "compaction": {"type": "integer", "description": "Which compaction point when anchor=compaction (-1 = latest, 0 = first)."},
            "direction": {"type": "string", "enum": ["before", "after"], "description": "Scan direction from anchor (defaults: before for compaction/latest, after for start)."},
            "filter": filter_schema(),
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 20},
            "order": {"type": "string", "enum": ["oldest_first", "newest_first"]},
            "cursor": {
              "type": "object",
              "description": "Pass next from the previous query unchanged, retaining its filter.",
              "required": ["end_sequence", "after_sequence", "order"],
              "properties": {
                "end_sequence": {"type": "integer", "minimum": 0},
                "after_sequence": {"type": "integer", "minimum": 0},
                "order": {"type": "string", "enum": ["oldest_first", "newest_first"]}
              }
            }
          }
        }),
      },
    ]
  }

  fn run_on(
    reader: &SessionReader,
    session_id: &str,
    cross_session: bool,
    operation: Operation,
  ) -> Result<Value, String> {
    match operation {
      Operation::Query(args) => run_query(reader, session_id, cross_session, args),
      Operation::Read(args) => run_read(reader, session_id, args),
    }
  }

  /// The operation a call asks for, or why its arguments do not fit.
  fn parse_operation(call: &ToolCall) -> Result<Operation, String> {
    match call.name.as_str() {
      "history_read" => call.parse_arguments().map(Operation::Read),
      "history_query" => call.parse_arguments().map(Operation::Query),
      _ => Err(format!("unknown tool: {}", call.name)),
    }
  }

  pub async fn execute_for(
    &self,
    reader: &SessionReader,
    session_id: &str,
    cross_session: bool,
    call: &ToolCall,
    control: &ExecutionControl,
  ) -> ToolOutcome {
    if control.is_cancelled() {
      return ToolOutcome::Cancelled;
    }
    let mut normalized = call.clone();
    if let Some(specification) =
      self.get_specifications().into_iter().find(|tool| tool.name == call.name)
    {
      normalized.arguments =
        match super::arguments::normalize(&call.arguments, &specification.input_schema) {
          Ok(arguments) => arguments,
          Err(error) => return ToolOutcome::Failed(error),
        };
    }
    let operation = match Self::parse_operation(&normalized) {
      Ok(operation) => operation,
      Err(error) => {
        return ToolOutcome::Failed(super::arguments::error(
          &call.name,
          error,
          match call.name.as_str() {
            "history_read" => r#"{"sequence":0} or {"anchor":"compaction","offset":-1,"before":5}"#,
            _ => "{} (defaults to user messages; or use anchor=start|compaction|latest)",
          },
        ));
      }
    };
    let reader = reader.clone();
    let session_id = session_id.to_owned();
    // SQLite dispatch is synchronous; keep it off the executor's async thread. Await completion
    // even after cancellation, so a started read is not left running behind its result.
    let result =
      crate::utils::blocking::io(move || Self::run_on(&reader, &session_id, cross_session, operation))
        .await;
    if control.is_cancelled() {
      return ToolOutcome::Cancelled;
    }
    match result {
      Ok(Ok(output)) => ToolOutcome::Success(output),
      Ok(Err(error)) => ToolOutcome::Failed(error),
      Err(error) => ToolOutcome::Failed(error.to_string()),
    }
  }
}

fn run_query(
  reader: &SessionReader,
  session_id: &str,
  cross_session: bool,
  args: QueryArgs,
) -> Result<Value, String> {
  let limit = args.limit.unwrap_or(20);
  let filter = args.filter.unwrap_or_else(default_user_filter);
  let (end_now, compactions_now) = reader.history_summary().map_err(|e| e.to_string())?;

  let (page_order, start_after, anchor_label, anchor_seq) = if let Some(cursor) = &args.cursor {
    let order = args.order.unwrap_or(cursor.order);
    (order, None, None, None)
  } else {
    let (anchor, direction) = match args.anchor {
      Some(HistoryAnchor::Start) => (HistoryAnchor::Start, args.direction.unwrap_or(Direction::After)),
      Some(HistoryAnchor::Latest) => {
        (HistoryAnchor::Latest, args.direction.unwrap_or(Direction::Before))
      }
      Some(HistoryAnchor::Compaction) => {
        (HistoryAnchor::Compaction, args.direction.unwrap_or(Direction::Before))
      }
      None => match args.order {
        Some(HistoryOrder::OldestFirst) => (HistoryAnchor::Start, Direction::After),
        Some(HistoryOrder::NewestFirst) => (HistoryAnchor::Latest, Direction::Before),
        None if !cross_session && !compactions_now.is_empty() => {
          (HistoryAnchor::Compaction, args.direction.unwrap_or(Direction::Before))
        }
        None => (HistoryAnchor::Latest, args.direction.unwrap_or(Direction::Before)),
      },
    };
    let (order, start_after, seq) = match (anchor, direction) {
      (HistoryAnchor::Start, Direction::After) => (HistoryOrder::OldestFirst, None, Some(0)),
      (HistoryAnchor::Start, Direction::Before) => {
        return Err("direction \"before\" cannot be used with anchor \"start\"".into());
      }
      (HistoryAnchor::Latest, Direction::Before) => (HistoryOrder::NewestFirst, None, Some(end_now)),
      (HistoryAnchor::Latest, Direction::After) => {
        return Err("direction \"after\" cannot be used with anchor \"latest\"".into());
      }
      (HistoryAnchor::Compaction, Direction::Before) => {
        let seq = resolve_compaction(&compactions_now, args.compaction)?;
        (HistoryOrder::NewestFirst, Some(seq), Some(seq))
      }
      (HistoryAnchor::Compaction, Direction::After) => {
        let seq = resolve_compaction(&compactions_now, args.compaction)?;
        (HistoryOrder::OldestFirst, seq.checked_sub(1), Some(seq))
      }
    };
    if let Some(explicit_order) = args.order
      && explicit_order != order
    {
      return Err("order conflicts with anchor/direction".into());
    }
    (order, start_after, Some(anchor.as_str()), seq)
  };

  let page = reader
    .query_history_compact(
      filter,
      HistoryPageRequest { limit, order: page_order, cursor: args.cursor },
      start_after,
    )
    .map_err(|e| e.to_string())?;
  let compaction_seq = page.compactions.last().copied();
  let items: Vec<Value> = page
    .items
    .into_iter()
    .map(|row| json!([row.sequence, row.generation, row.recorded_at, row.kind, row.preview]))
    .collect();
  Ok(json!({
    "session": session_id,
    "anchor": anchor_label,
    "anchor_seq": anchor_seq,
    "compaction_seq": compaction_seq,
    "compactions": page.compactions,
    "end_seq": page.end_sequence,
    "columns": ["seq", "gen", "at", "type", "preview"],
    "items": items,
    "next": page.next,
  }))
}

fn run_read(reader: &SessionReader, session_id: &str, args: ReadArgs) -> Result<Value, String> {
  if args.sequence.is_some() && args.anchor.is_some() {
    return Err("specify either sequence or anchor, not both".into());
  }
  if args.sequence.is_none() && args.anchor.is_none() {
    return Err("specify sequence or anchor (start, compaction, latest)".into());
  }
  let (end_seq, compactions) = reader.history_summary().map_err(|e| e.to_string())?;
  let compaction_seq = compactions.last().copied();
  let target_seq = match (args.sequence, args.anchor) {
    (Some(seq), None) => {
      if args.offset == 0 {
        Some(seq)
      } else if end_seq == 0 {
        None
      } else {
        Some(apply_offset(seq, args.offset, end_seq))
      }
    }
    (None, Some(HistoryAnchor::Start)) => {
      (end_seq > 0).then(|| apply_offset(0, args.offset, end_seq))
    }
    (None, Some(HistoryAnchor::Latest)) => {
      (end_seq > 0).then(|| apply_offset(end_seq - 1, args.offset, end_seq))
    }
    (None, Some(HistoryAnchor::Compaction)) => {
      let base = resolve_compaction(&compactions, args.compaction)?;
      (end_seq > 0).then(|| apply_offset(base, args.offset, end_seq))
    }
    _ => unreachable!(),
  };
  let items = match target_seq {
    Some(seq) => reader
      .read_history_around(seq, args.before, args.after)
      .map_err(|e| e.to_string())?
      .into_iter()
      .map(compact_expanded)
      .collect::<Vec<_>>(),
    None => Vec::new(),
  };
  Ok(json!({
    "session": session_id,
    "anchor_seq": target_seq,
    "compaction_seq": compaction_seq,
    "end_seq": end_seq,
    "items": items,
  }))
}

impl ToolExecutor for HistoryTools {
  async fn execute(&self, call: &ToolCall, control: &ExecutionControl) -> ToolOutcome {
    self.execute_for(&self.reader, "", false, call, control).await
  }
}
