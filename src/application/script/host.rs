//! Broker loop. Every request (including commands) is untrusted; the worker has
//! neither a session credential nor an application handle. Only a normal exit
//! with a final result may reach commit.
use super::{files::Files, *};
use crate::application::context::Workspace;
use crate::{
  application::capabilities::{ToolDelivery, ToolSwitches},
  capability::Capability,
};
use serde_json::Value;
use std::{process::Stdio, time::Duration};
use tokio::{
  io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
  process::Command,
};
const FRAME: usize = 5 << 20;
const OUTPUT: usize = 64 << 10;
fn err(e: impl std::fmt::Display) -> String {
  e.to_string()
}
fn commands(slot: &SessionSlot, settings: &ToolSwitches) -> Vec<Tool> {
  let mut tools = services::commands(&settings.script_permissions);
  for c in Capability::ALL {
    if c.command_backed()
      && settings.enabled(c)
      && (settings.delivery(c) == ToolDelivery::Command || c == Capability::ExtensionDiscovery)
    {
      tools.extend(crate::application::shortcuts::command(c));
      tools.extend(slot.tools.specifications(c, ToolDelivery::Command));
    }
  }
  for r in crate::extensions::catalog::registrations() {
    let c = Capability::from_permission(r.permission);
    if settings.enabled(c) && settings.delivery(c) == ToolDelivery::Command {
      tools.push(r.tool())
    }
  }
  tools
}
async fn invoke(
  slot: &Arc<SessionSlot>,
  control: &ExecutionControl,
  tools: &[Tool],
  a: &Value,
) -> Result<Value, String> {
  if a[0] == "commands" {
    return Ok(json!(tools.iter().map(|t| &t.name).collect::<Vec<_>>()));
  }
  let tool =
    tools.iter().find(|t| a[1] == t.name).ok_or("command is not enabled; see wish.commands()")?;
  if a[0] == "help" {
    return Ok(json!(tool));
  }
  if !a[2].is_object() || a[2].to_string().len() > 128 << 10 {
    return Err("invalid command arguments".into());
  }
  let mut call = ToolCall {
    call_id: uuid::Uuid::new_v4().to_string(),
    name: tool.name.clone(),
    arguments: a[2].clone(),
  };
  slot.tools.resolve_command(&mut call)?;
  let mut value = if matches!(call.name.as_str(), "mcp" | "skill") {
    crate::application::command_trace::record_use(slot, &call.name, call.arguments.clone())
      .await
      .map_err(err)?;
    Box::pin(services::invoke(slot, &call.name, call.arguments))
      .await
      .map_err(|e| e.public_message().to_owned())?
  } else {
    let traced = crate::application::command_trace::trace(
      slot,
      &call,
      slot.tools.execute_command(&call, control),
    );
    match Box::pin(traced).await.map_err(err)? {
      ToolOutcome::Report { output, failed: false, .. }
      | ToolOutcome::Success(output)
      | ToolOutcome::SuccessWithMetadata { output, .. }
      | ToolOutcome::SuccessWithInput { output, .. } => output,
      ToolOutcome::SuccessWithProjection { model_output, .. } => model_output,
      ToolOutcome::Report { text, .. } | ToolOutcome::Failed(text) => return Err(text),
      ToolOutcome::Unknown(text) => return Err(format!("outcome unknown, do not retry: {text}")),
      ToolOutcome::Cancelled => return Err("cancelled".into()),
    }
  };
  slot.aliases.shorten_value(&mut value);
  Ok(value)
}
struct Completed {
  files: Option<Files>,
  workspace: Option<Workspace>,
  output: Value,
  edits: Value,
}
async fn execute(
  slot: Arc<SessionSlot>,
  settings: &ToolSwitches,
  call: &ToolCall,
  control: &ExecutionControl,
) -> Result<Completed, String> {
  let code = call.arguments["code"]
    .as_str()
    .filter(|v| v.len() <= 256 << 10)
    .ok_or("expected code up to 256 KiB")?;
  let context = call.name == "context";
  let (mut files, mut workspace, tools) = if context {
    (None, Some(Workspace::open(slot.clone()).await?), Vec::new())
  } else {
    (Some(Files::new(slot.clone(), settings).await?), None, commands(&slot, settings))
  };
  let mut child = Command::new(std::env::current_exe().map_err(err)?)
    .arg("--script-worker")
    .env_clear()
    .current_dir("/")
    .stdin(Stdio::piped())
    .stdout(Stdio::piped())
    .stderr(Stdio::null())
    .kill_on_drop(true)
    .spawn()
    .map_err(err)?;
  let mut input = child.stdin.take().unwrap();
  let mut output = BufReader::new(child.stdout.take().unwrap());
  input.write_all(format!("{}\n", json!([code, context])).as_bytes()).await.map_err(err)?;
  let mut logs = vec![];
  let mut size = 0;
  let mut transferred = 0;
  let mut calls = 0;
  for _ in 0..1024 {
    let mut line = Vec::new();
    let len =
      (&mut output).take(FRAME as u64 + 1).read_until(b'\n', &mut line).await.map_err(err)?;
    if len == 0 {
      return Err("script worker stopped (resource limit or runtime error)".into());
    }
    if len > FRAME {
      return Err("script message too large".into());
    }
    transferred += len;
    if slot.get_descriptor().tools != *settings {
      return Err("permissions changed".into());
    }
    let a: Value = serde_json::from_slice(&line[1..]).map_err(err)?;
    match line[0] {
      b'!' => {
        if size + len > OUTPUT {
          return Err("script result exceeds 64 KiB".into());
        }
        if !child.wait().await.map_err(err)?.success() {
          return Err("script worker failed".into());
        }
        let diff = call.arguments["check_diff"] == true;
        let (files, edits) = tokio::task::spawn_blocking(move || {
          let edits = files.as_mut().map(|f| f.summary(diff)).unwrap_or_else(|| json!([]));
          (files, edits)
        })
        .await
        .map_err(err)?;
        let mut output = json!({"result":a,"logs":logs});
        if !edits.as_array().unwrap().is_empty() {
          output["edits"] = edits.clone()
        }
        if output.to_string().len() > 128 << 10 {
          return Err("script output too large".into());
        }
        return Ok(Completed { files, workspace, output, edits });
      }
      b'-' => {
        let e = a.as_str().unwrap_or("JavaScript exception");
        return Err(e[..e.floor_char_boundary(8192)].into());
      }
      b'?' => {}
      _ => return Err("invalid worker response".into()),
    }
    let op = a[0].as_str().ok_or("invalid operation")?;
    let result = match op {
      "log" => {
        size += len;
        if size > OUTPUT {
          return Err("log limit exceeded".into());
        }
        logs.push(json!(&a.as_array().ok_or("invalid log")?[1..]));
        Ok(Value::Null)
      }
      // A context worker never falls through to a file or command capability,
      // even if it sends arbitrary frames on the pipe.
      _ if context => Box::pin(workspace.as_mut().unwrap().request(&a, &slot)).await,
      "commands" | "help" | "call" => {
        if op == "call" {
          calls += 1;
          if calls > 32 {
            return Err("command limit exceeded".into());
          }
        }
        invoke(&slot, control, &tools, &a).await
      }
      _ => {
        let (f, result) = tokio::task::spawn_blocking(move || {
          let result = files.as_mut().unwrap().request(&a);
          (files, result)
        })
        .await
        .map_err(err)?;
        files = f;
        result
      }
    };
    let mut reply = match result {
      Ok(value) => json!({"value":value}),
      Err(error) => json!({"error":error}),
    }
    .to_string();
    if reply.len() > FRAME {
      reply = r#"{"error":"bridge result too large"}"#.into()
    }
    transferred += reply.len();
    if transferred > 48 << 20 {
      return Err("transfer limit exceeded".into());
    }
    reply.push('\n');
    input.write_all(reply.as_bytes()).await.map_err(err)?;
  }
  Err("script operation limit exceeded".into())
}
pub(super) async fn run(
  slot: Arc<SessionSlot>,
  call: &ToolCall,
  control: &ExecutionControl,
) -> ToolOutcome {
  static LIMIT: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(4);
  let Ok(_permit) = LIMIT.try_acquire() else {
    return ToolOutcome::Failed("script workers busy".into());
  };
  let settings = slot.get_descriptor().tools;
  let context = call.name == "context";
  if context && (!settings.context || control.run.is_none()) {
    return ToolOutcome::Failed("context disabled or outside a foreground run".into());
  }
  if !context && settings.shell {
    return ToolOutcome::Failed("script disabled".into());
  }
  let timeout = call.arguments["timeout"].as_f64().unwrap_or(10.);
  if !(0.001..=60.).contains(&timeout) {
    return ToolOutcome::Failed("timeout must be 0.001–60 seconds".into());
  }
  let Some(app) = slot.app.upgrade() else { return ToolOutcome::Cancelled };
  let worker_control = control.child();
  let _cancel = worker_control.cancel_on_drop();
  let work = tokio::time::timeout(
    Duration::from_secs_f64(timeout),
    execute(slot.clone(), &settings, call, &worker_control),
  );
  let done = tokio::select! {
    _=app.lifecycle.stop.cancelled()=>return ToolOutcome::Cancelled,
    done=control.run_until_cancelled(work)=>done,
  };
  let Completed { files, workspace, output, edits } = match done {
    None => return ToolOutcome::Cancelled,
    Some(Err(_)) if context => {
      return ToolOutcome::Failed(
        "context timed out; state and edits discarded; provider calls may have run".into(),
      );
    }
    Some(Ok(Err(e))) if context => {
      return ToolOutcome::Failed(format!("{e}; state and edits discarded"));
    }
    Some(Err(_)) => {
      return ToolOutcome::Failed(
        "script timed out; staged files discarded; commands may have run".into(),
      );
    }
    Some(Ok(Err(e))) => {
      return ToolOutcome::Failed(format!("{e}; staged files discarded; commands may have run"));
    }
    Some(Ok(Ok(v))) => v,
  };
  let update = slot.update_lock.clone().lock_owned().await;
  if control.is_cancelled()
    || slot.require_live().is_err()
    || slot.get_descriptor().tools != settings
  {
    return ToolOutcome::Cancelled;
  }
  if let Some(workspace) = workspace {
    let call_id = call.call_id.clone();
    let control = control.clone();
    return match tokio::task::spawn_blocking(move || {
      let _update = update;
      workspace.finish(&slot, &control, &call_id)
    })
    .await
    {
      Ok(Ok(())) => ToolOutcome::Report {
        text: output.to_string(),
        output,
        metadata: Value::Null,
        failed: false,
      },
      Ok(Err(e)) => ToolOutcome::Failed(e),
      Err(_) => ToolOutcome::Unknown("context state publication interrupted".into()),
    };
  }
  match tokio::task::spawn_blocking(move || {
    let _update = update;
    files.unwrap().commit()
  })
  .await
  {
    Ok(Ok(())) => ToolOutcome::Report {
      text: output.to_string(),
      output,
      metadata: json!({"edits":edits}),
      failed: false,
    },
    Ok(Err(e)) => ToolOutcome::Failed(e),
    Err(e) => ToolOutcome::Unknown(e.to_string()),
  }
}
