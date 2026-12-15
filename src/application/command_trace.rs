//! Durable timeline observations for CLI command invocations, without duplicating shell outputs.
use super::{
  error::{ApplicationError, blocking},
  session::SessionSlot,
};
use crate::session::{ToolCall, ToolOutcome};
use serde_json::{Value, json};
use std::sync::Arc;

async fn record(slot: &Arc<SessionSlot>, value: Value) -> Result<(), ApplicationError> {
  let sender = slot.sender.clone();
  blocking(move || Ok(sender.record_application_event(value)?)).await?;
  let _ = slot.events.send(json!({"type": "history_changed"}));
  Ok(())
}

pub async fn record_use(
  slot: &Arc<SessionSlot>,
  name: &str,
  arguments: Value,
) -> Result<(), ApplicationError> {
  record(slot, json!({"type": "command_tool_use", "name": name, "arguments": arguments})).await
}

/// Unlike a passive command trace, a question is interactive. Its card must address
/// the exact live form, even for simultaneous identical questions. Command calls
/// have no native ToolResult, so retain only the form decision for later readers.
pub(super) async fn trace(
  slot: &Arc<SessionSlot>,
  call: &ToolCall,
  execute: impl Future<Output = ToolOutcome>,
) -> Result<ToolOutcome, ApplicationError> {
  if call.name != "ask_user" {
    record_use(slot, &call.name, call.arguments.clone()).await?;
    return Ok(execute.await);
  }
  record(
    slot,
    json!({"type":"command_tool_use", "name":call.name,
    "arguments":call.arguments, "question_id":call.call_id}),
  )
  .await?;
  let outcome = execute.await;
  if let ToolOutcome::Report { output, failed: false, .. } = &outcome {
    let value = json!({"type":"command_question_finished", "question_id":call.call_id,
      "status":output["status"], "answers":output["answers"]});
    // An answer already delivered must never look like a failed command to retry.
    if let Err(error) = record(slot, value).await {
      eprintln!("recording question decision: {error}");
    }
  }
  Ok(outcome)
}
