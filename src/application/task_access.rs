//! Session-scoped task operations and completion notifications, independent of HTTP.
use super::{app::App, bridge_access, error::ApplicationError, session::SessionSlot};
use crate::{
  executor::ExecutionControl,
  task::{TaskError, TaskOperation},
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::sync::Arc;
#[derive(Deserialize, Serialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub enum TaskRequest {
  List {
    #[serde(default)]
    running: bool,
  },
  BackgroundForeground,
  Show {
    task_id: String,
  },
  Background {
    task_id: String,
  },
  Remove {
    task_id: String,
  },
  Execute {
    operation: TaskOperation,
  },
}
impl TaskRequest {
  fn launches(&self) -> bool {
    matches!(self, Self::Execute { operation: TaskOperation::Start { .. } })
  }
  async fn admit_start(
    &self,
    slot: &Arc<SessionSlot>,
  ) -> Result<Option<tokio::sync::OwnedRwLockReadGuard<()>>, ApplicationError> {
    if !self.launches() {
      return Ok(None);
    }
    slot.check_admission()?;
    if slot.get_descriptor().tools.shell {
      slot.ensure_working_directory().await?;
    }
    Ok(Some(slot.admit()?))
  }
}
/// The same safe defaults and actionable errors apply to tools and HTTP/CLI calls.
pub fn parse_request(arguments: &Value) -> Result<TaskRequest, ApplicationError> {
  let invalid = |reason: String| {
    ApplicationError::invalid(crate::tool::arguments::error("task", reason, r#"{"action":"list"}"#))
  };
  let mut schema = specification().input_schema;
  // An omitted action means the read-only list operation. Stdin whitespace is actual data.
  schema["required"] = serde_json::json!([]);
  schema["properties"]["operation"]["properties"]["data"]["x-preserve-whitespace"] = true.into();
  let mut value = crate::tool::arguments::normalize(arguments, &schema).map_err(invalid)?;
  if value.get("action").is_none_or(|action| {
    action.is_null() || action.as_str().is_some_and(|text| text.trim().is_empty())
  }) {
    value["action"] = "list".into();
  }
  if value["action"] == "execute"
    && value["operation"]["operation"] == "start"
    && value["operation"].get("timeout").is_none()
  {
    value["operation"]["timeout"] = 0.into();
  }
  serde_json::from_value(value)
    .map_err(|error| invalid(format!("{error}; run `wish task --help` for action-specific fields")))
}

fn failure(error: TaskError) -> ApplicationError {
  error.into()
}
pub async fn as_session(
  app: Arc<App>,
  id: String,
  token: Option<&str>,
  request: TaskRequest,
) -> Result<Value, ApplicationError> {
  let slot = bridge_access::authenticate_session(&app, &id, token).await?;
  let _admission = request.admit_start(&slot).await?;
  if !matches!(request, TaskRequest::Execute { operation: TaskOperation::Poll { .. } }) {
    let arguments = serde_json::to_value(&request).map_err(ApplicationError::internal)?;
    super::command_trace::record_use(&slot, "task", arguments).await?;
  }
  execute_admitted(&app, slot, request, false).await
}
#[derive(Default, Deserialize)]
#[serde(rename_all = "snake_case")]
enum TaskView {
  #[default]
  Full,
  Background,
  RunningCount,
  FinishedIds,
}
#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct TaskQuery {
  view: TaskView,
  start: usize,
  limit: Option<usize>,
  filter: Option<String>,
  query: String,
}

/// The sidebar never needs edit captures or output paths to draw its rows. In particular,
/// checking the badge must not open a cold session's persisted task history.
pub async fn query(app: Arc<App>, id: String, query: TaskQuery) -> Result<Value, ApplicationError> {
  if matches!(query.view, TaskView::Full) {
    return as_user(app, id, TaskRequest::List { running: false }).await;
  }
  let slot = app.get_session(&id).await?;
  app.lifecycle.require_open()?;
  slot.require_live()?;
  if matches!(query.view, TaskView::RunningCount) {
    let running = slot.tools.tasks().map(|t| t.background_running()).transpose()?.unwrap_or(0);
    return Ok(serde_json::json!({"running":running}));
  }
  let shell = slot.tools.task_manager().await?;
  if matches!(query.view, TaskView::FinishedIds) {
    return Ok(serde_json::json!({"ids":shell.finished_background_ids()?}));
  }
  let running = match query.filter.as_deref() {
    None | Some("all") => None,
    Some("running") => Some(true),
    Some("finished") => Some(false),
    _ => return Err(ApplicationError::invalid("invalid background task filter")),
  };
  let limit = query.limit.unwrap_or(40);
  if limit > 100 {
    return Err(ApplicationError::invalid("task limit cannot exceed 100"));
  }
  Ok(shell.background_page(query.start, limit, running, &query.query)?)
}

pub async fn as_user(
  app: Arc<App>,
  id: String,
  request: TaskRequest,
) -> Result<Value, ApplicationError> {
  let slot = app.get_session(&id).await?;
  execute(&app, slot, request, true).await
}
pub(crate) async fn execute(
  app: &Arc<App>,
  slot: Arc<SessionSlot>,
  request: TaskRequest,
  user_request: bool,
) -> Result<Value, ApplicationError> {
  let _admission = request.admit_start(&slot).await?;
  execute_admitted(app, slot, request, user_request).await
}
async fn execute_admitted(
  app: &Arc<App>,
  slot: Arc<SessionSlot>,
  request: TaskRequest,
  user_request: bool,
) -> Result<Value, ApplicationError> {
  app.lifecycle.require_open()?;
  slot.require_live()?;
  if !slot.get_descriptor().tools.shell && (!user_request || request.launches()) {
    return Err(ApplicationError::shell_disabled());
  }
  let shell = slot.tools.task_manager().await?;
  let epoch = slot.get_schedule_epoch();
  let result = match request {
    TaskRequest::BackgroundForeground => {
      let mut detached = Vec::new();
      for task in shell.list().map_err(failure)?["tasks"].as_array().into_iter().flatten() {
        if task["process"]["status"] == "running" && task["background"] == false {
          let id = task["task_id"]
            .as_str()
            .ok_or_else(|| ApplicationError::internal("task snapshot is missing task_id"))?;
          // A task can finish between the snapshot and this operation.
          if let Ok(result) = shell.background(id).await {
            slot.tools.notify_background(&result, task["command"].clone(), Some(epoch)).await;
            detached.push(result);
          }
        }
      }
      serde_json::json!({"tasks":detached})
    }
    TaskRequest::List { running } => {
      let full = shell.list().map_err(failure)?;
      if user_request { full } else { compact_task_list(&full, running) }
    }
    TaskRequest::Show { task_id } => shell.show(&task_id).map_err(failure)?,
    TaskRequest::Remove { task_id } => shell.remove(&task_id).await.map_err(failure)?,
    TaskRequest::Background { task_id } => shell.background(&task_id).await.map_err(failure)?,
    TaskRequest::Execute { operation } => {
      let control = ExecutionControl::new();
      let guard = control.cancel_on_drop();
      let result = app.lifecycle.until_shutdown(shell.run(operation, &control)).await?;
      drop(guard);
      result.map_err(failure)?
    }
  };
  if result["process"]["status"] == "running"
    && let Some(id) = result["execution_id"].as_str()
  {
    let task = shell.show(id).map_err(failure)?;
    if task["background"] == true {
      slot.tools.notify_background(&result, task["command"].clone(), Some(epoch)).await;
    }
  }
  Ok(result)
}

/// Compact tabular JSON for model tools and `wish task list`.
fn compact_task_list(full: &Value, running_only: bool) -> Value {
  let items: Vec<Value> = full["tasks"]
    .as_array()
    .into_iter()
    .flatten()
    .filter(|task| !running_only || task["process"]["status"] == "running")
    .map(|task| {
      let id = task["task_id"].as_str().unwrap_or("?");
      let raw_status = task["process"]["status"].as_str().unwrap_or("?");
      let status = match (raw_status, task["process"]["exit_code"].as_i64()) {
        ("exited", Some(code)) => format!("exited:{code}"),
        _ => raw_status.to_owned(),
      };
      let mode = if task["background"] == true { "bg" } else { "fg" };
      let command = task["command"].as_str().unwrap_or_default().replace('\n', " ");
      serde_json::json!([id, status, mode, command])
    })
    .collect();
  serde_json::json!({
    "columns": ["id", "status", "mode", "command"],
    "items": items,
  })
}

/// Task management is one optional tool; its argument protocol is also used by the CLI bridge.
pub fn specification() -> crate::protocol::Tool {
  crate::protocol::Tool {
    name: "task".into(),
    description: "Manage this session's shell tasks. list returns compact tabular JSON {columns,items} (set running:true for active tasks only); show returns full details including output_path and edits. background detaches a running shell without restarting it, remove deletes completed tasks, and execute runs start/poll/write/kill. For execute, provide an operation object with an operation name and its arguments. start accepts command, timeout (soft wait in seconds, 0 returns immediately), interactive, data, encoding; poll accepts execution_id, offset, max_bytes, wait_ms, encoding; write accepts execution_id, data, close, encoding; kill accepts execution_id, mode (graceful/force).".into(),
    input_schema: serde_json::json!({"type":"object","required":["action"],"properties":{
      "action":{"type":"string","enum":["list","show","background","remove","execute"]},
      "running":{"type":"boolean","description":"Only for list: return running tasks only"},
      "task_id":{"type":"string"},"operation":{"type":"object","required":["operation"],"properties":{
        "operation":{"type":"string","enum":["start","poll","write","kill"]},
        "command":{"type":"string"},"timeout":{"type":"number"},"interactive":{"type":"boolean"},
        "execution_id":{"type":"string"},"data":{"type":"string"},"close":{"type":"boolean"},
        "encoding":{"type":"string","enum":["utf8","base64"]},"offset":{"type":"integer","minimum":0},
        "max_bytes":{"type":"integer","minimum":0},"wait_ms":{"type":"integer","minimum":0},
        "mode":{"type":"string","enum":["graceful","force"]}},"additionalProperties":false}},"additionalProperties":false}),
  }
}
