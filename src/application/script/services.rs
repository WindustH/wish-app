//! Only the script host dispatches these structured requests. No shell, bearer
//! token, executable, alternate skill root or server URL comes from the worker.
use super::{SessionSlot, Tool, permissions::Permissions};
use crate::application::{
  bridge_access::CommandSource, error::ApplicationError, mcp_access as mcp, skill_access as skill,
};
use serde::Deserialize;
use serde_json::{Value, json};
use std::sync::Arc;

pub(super) fn commands(grants: &Permissions) -> Vec<Tool> {
  let mut tools = vec![];
  if grants.mcp {
    tools.push(Tool {
      name: "mcp".into(),
      description: "List enabled MCP servers and tools (optional server); describe a tool by server and tool; call with arguments. Binary results use /shell/mcp subject to file permissions. Calls take effect immediately.".into(),
      input_schema: json!({"type":"object","required":["action"],"additionalProperties":false,"properties":{
        "action":{"enum":["list","describe","call"]},"server":{"type":"string"},"tool":{"type":"string"},"arguments":{"type":"object"}}}),
    });
  }
  if grants.skills {
    tools.push(Tool {
      name: "skill".into(),
      description: "List available skills, find by query, or show instructions by name. Reading a skill does not grant filesystem access or run scripts.".into(),
      input_schema: json!({"type":"object","required":["action"],"additionalProperties":false,"properties":{
        "action":{"enum":["list","find","show"]},"query":{"type":"string"},"name":{"type":"string"}}}),
    });
  }
  tools
}

#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
enum Mcp {
  List { server: Option<String> },
  Describe { server: String, tool: String },
  Call(mcp::CallInput),
}
#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
enum Skill {
  List {},
  Find { query: String },
  Show { name: String },
}

pub(super) async fn invoke(
  slot: &Arc<SessionSlot>,
  name: &str,
  args: Value,
) -> Result<Value, ApplicationError> {
  let app = slot.app.upgrade().ok_or_else(ApplicationError::not_found)?;
  let source = CommandSource::Script(slot);
  let invalid = |_: serde_json::Error| {
    ApplicationError::invalid(format!("Invalid {name} arguments; see wish.help('{name}')"))
  };
  match name {
    "mcp" => match serde_json::from_value(args).map_err(invalid)? {
      Mcp::List { server } => mcp::servers(app, source, mcp::ServersQuery { server }).await,
      Mcp::Describe { server, tool } => {
        mcp::tool(app, source, mcp::ToolQuery { server, name: tool }).await
      }
      Mcp::Call(input) => mcp::call(app, source, input).await,
    },
    "skill" => {
      let query = match serde_json::from_value(args).map_err(invalid)? {
        Skill::List {} => None,
        Skill::Find { query } => Some(query),
        Skill::Show { name } => {
          let mut shown = skill::session_show(app, source, name).await?;
          if let Some(fields) = shown.as_object_mut() {
            fields.remove("dir");
          }
          return Ok(shown);
        }
      };
      skill::session_list(app, source, skill::SkillsQuery { query }).await
    }
    _ => Err(ApplicationError::not_found()),
  }
}
