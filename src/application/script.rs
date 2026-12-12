pub mod permissions;
pub const AVAILABLE: bool =
  cfg!(all(target_os = "linux", any(target_arch = "x86_64", target_arch = "aarch64")));
use super::session::SessionSlot;
use crate::{
  executor::ExecutionControl,
  protocol::Tool,
  session::{ToolCall, ToolOutcome},
};
use serde_json::json;
use std::sync::Arc;
pub fn specification() -> Tool {
  Tool {
    name: "script".into(),
    description: include_str!("script/api.txt").into(),
    input_schema: json!({"type":"object","required":["code"],"additionalProperties":false,"properties":{"code":{"type":"string","x-preserve-whitespace":true},"timeout":{"type":"number","exclusiveMinimum":0,"maximum":60},"check_diff":{"type":"boolean"}}}),
  }
}
pub async fn run(
  slot: Arc<SessionSlot>,
  call: &ToolCall,
  control: &ExecutionControl,
) -> ToolOutcome {
  #[cfg(all(target_os = "linux", any(target_arch = "x86_64", target_arch = "aarch64")))]
  {
    return host::run(slot, call, control).await;
  }
  #[allow(unreachable_code)]
  ToolOutcome::Failed("isolated scripts unavailable on this host".into())
}
#[cfg(all(target_os = "linux", any(target_arch = "x86_64", target_arch = "aarch64")))]
mod files;
#[cfg(all(target_os = "linux", any(target_arch = "x86_64", target_arch = "aarch64")))]
mod host;
#[cfg(all(target_os = "linux", any(target_arch = "x86_64", target_arch = "aarch64")))]
mod services;
#[cfg(all(target_os = "linux", any(target_arch = "x86_64", target_arch = "aarch64")))]
pub(crate) mod worker;
/// Path-taking tools must consume the authorized bytes rather than reopen an
/// attacker-replaceable path after checking it.
pub(crate) async fn snapshot(
  slot: Arc<SessionSlot>,
  path: &str,
) -> Result<tempfile::NamedTempFile, String> {
  #[cfg(all(target_os = "linux", any(target_arch = "x86_64", target_arch = "aarch64")))]
  {
    let settings = slot.get_descriptor().tools;
    let files = files::Files::new(slot, &settings).await?;
    let path = path.to_owned();
    return tokio::task::spawn_blocking(move || {
      use std::io::Write;
      let bytes = files.snapshot(&path)?;
      let mut tmp = tempfile::NamedTempFile::new().map_err(|e| e.to_string())?;
      tmp.write_all(&bytes).map_err(|e| e.to_string())?;
      Ok(tmp)
    })
    .await
    .map_err(|e| e.to_string())?;
  }
  #[allow(unreachable_code)]
  Err("isolated file access unavailable".into())
}
