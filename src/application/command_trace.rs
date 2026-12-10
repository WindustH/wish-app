//! Durable timeline observations for CLI command invocations, without duplicating shell outputs.
use super::{
  error::{ApplicationError, blocking},
  session::SessionSlot,
};
use serde_json::{Value, json};
use std::sync::Arc;

pub async fn record_use(
  slot: &Arc<SessionSlot>,
  name: &str,
  arguments: Value,
) -> Result<(), ApplicationError> {
  let sender = slot.sender.clone();
  let value = json!({"type": "command_tool_use", "name": name, "arguments": arguments});
  blocking(move || Ok(sender.record_application_event(value)?)).await?;
  let _ = slot.events.send(json!({"type": "history_changed"}));
  Ok(())
}
