//! Builds and persists the application agent instructions for each generation.
use super::capabilities::{ToolDelivery, ToolSwitches};
use crate::protocol::{ContentBlock, Message};
const AGENT_INSTRUCTIONS: &str =
  "You are the agent operating this session. Use the provided tools to complete the user's task.";
/// Instructions follow delivery settings, so command-backed capabilities are discoverable
/// without advertising a second route for capabilities already supplied as tools.
pub fn agent_instructions(switches: ToolSwitches) -> String {
  let mut text = AGENT_INSTRUCTIONS.to_owned();
  if switches.shell {
    let mut commands = vec![
      "`wish docs` — offline manual: configuration, architecture and operation (list/show/search)",
      "`wish mcp` — MCP services",
      "`wish skill` — discover/read skills",
    ];
    use crate::capability::Capability;
    for capability in [
      Capability::Sessions,
      Capability::Task,
      Capability::Event,
      Capability::Blob,
      Capability::WebFetch,
      Capability::ImageGenerate,
      Capability::WebSearch,
      Capability::History,
      Capability::AskUser,
      Capability::Browser,
    ] {
      if switches.enabled(capability)
        && switches.delivery(capability) == ToolDelivery::Command
        && let Some(instruction) = capability.command_instruction()
      {
        commands.push(instruction);
      }
    }
    text.push_str("\n\n# Wish commands\n");
    text.push_str(&commands.join("\n"));
    text.push_str(
      "\nRun `wish <command> --help` for full usage. Availability follows session settings.",
    );
  }
  if switches.enabled(crate::capability::Capability::Script) {
    text.push_str("\n\n# Script environment\nShell is OFF. Use script, not system commands. fs.mounts() reports your grants. Use wish.commands(), wish.help(name) and await wish.call(name,args) for commands. If enabled, mcp lists, describes and calls configured MCP tools; skill lists, finds and reads skills. /workspace is session-private. /memory is shared across sessions when granted. Use $WISH_WORKSPACE for workspace Markdown links. Do not treat a host working directory as a filesystem grant.");
  }
  if switches.blob && !switches.shell {
    text.push_str("\n\n# File references\nUse [label]($WISH_WORKSPACE/file), [label](wish://blob/$WISH_SESSION_ID_0/$WISH_BLOB_ID_0) or [label]($WISH_BLOB_ROOT/$WISH_BLOB_ID_0). Optional location: #line=42, #page=3 or #time=12.5. Blob operations are limited to list, show and mention by ID.");
  }
  if switches.blob && switches.shell {
    text.push_str(
      "\n\n# File references\nIn your Markdown answer, use `[label](/absolute/path/file)` to create a clickable file mention without a tool call. Text line: `[label](/absolute/path/file.txt#line=42)` (1-based); PDF page: `[label](/absolute/path/file.pdf#page=3)` (1-based); video/audio time: `[label](/absolute/path/file.mp4#time=12.5)` (seconds). Existing blob: `[label](wish://blob/OWNER/ID)` with optional `#line=42`, `?page=3` or `?time=12.5`. Do not combine a line anchor with a page or time. Paths and blob IDs may use the registered $WISH_* session aliases; URL-encode spaces, # and other reserved characters in paths. These links open in the user's sidebar; they do not by themselves add files to the displayed Library.",
    );
  }
  text.push_str(&extension_instructions(switches));
  text
}

/// Discovery follows each capability's effective route, including mixed delivery and
/// the direct-tool fallback when the session shell is disabled.
fn extension_instructions(switches: ToolSwitches) -> String {
  use crate::capability::Capability;
  let mut direct = Vec::new();
  let mut commands = Vec::new();
  let mut tags = Vec::new();
  for (capability, name, tag) in [
    (Capability::ImageGenerate, "image generation", "image"),
    (Capability::WebFetch, "webpage reading", "fetch"),
    (Capability::WebSearch, "web search", "search"),
  ] {
    if switches.enabled(capability) {
      tags.push(tag);
      if switches.advertised(capability) {
        direct.push(name);
      } else {
        commands.push(name);
      }
    }
  }
  if direct.is_empty() && commands.is_empty() {
    return String::new();
  }
  let mut text = format!(
    "\n\n# Extension tools\nDiscover tool names and schemas before calling. Always filter search by tag ({}) instead of running an unfiltered search.",
    tags.join(", ")
  );
  if !direct.is_empty() {
    text.push_str(&format!(
      "\nDirect tools ({}): call `extension_tools` with {{\"action\":\"search\",\"tags\":[\"<tag>\"]}}, then {{\"action\":\"inspect\",\"tool\":\"TOOL\"}}; invoke the discovered tool.",
      direct.join(", ")
    ));
  }
  if !commands.is_empty() && !switches.shell {
    text.push_str("\nScript: await wish.call('extension_tools',{action:'search',tags:['search']}); inspect with {action:'inspect',tool:name}, then await wish.call(name,args).");
  } else if !commands.is_empty() {
    text.push_str(&format!(
      "\nShell ({}): `wish extension search <tag>` → `wish extension inspect TOOL` → `wish extension call TOOL --json '<arguments>'`.",
      commands.join(", ")
    ));
  }
  text
}
pub fn apply_agent_instructions(messages: &mut Vec<Message>, switches: ToolSwitches) {
  replace_agent_instructions(messages, agent_instructions(switches));
}
fn replace_agent_instructions(messages: &mut Vec<Message>, text: String) {
  let mut found = false;
  for message in messages.iter_mut() {
    if let Message::System { metadata, content } = message
      && metadata["source"] == "wish_agent_instructions"
    {
      *content = vec![ContentBlock::Text { text: text.clone() }];
      found = true;
    }
  }
  if !found {
    messages.insert(
      0,
      Message::System {
        metadata: serde_json::json!({"source":"wish_agent_instructions"}),
        content: vec![ContentBlock::Text { text }],
      },
    );
  }
}
pub fn persist_agent_instructions(
  session: &mut crate::session::Session,
  config: crate::session::SessionConfig,
  switches: ToolSwitches,
) -> Result<(), crate::session::SessionError> {
  if session.has_deferred_instruction("wish_agent_instructions") {
    if serde_json::to_value(session.get_config()).ok() == serde_json::to_value(&config).ok() {
      return Ok(());
    }
    return session.set_config(config);
  }
  session.set_system_instruction_config(
    "wish_agent_instructions".into(),
    agent_instructions(switches),
    config,
  )
}

/// A separate managed prefix keeps environment updates independent of capability instructions.
pub fn environment_instruction(
  enabled: bool,
  shell: &crate::task::ShellCommand,
  cwd: &std::path::Path,
  temp_dir: Option<&std::path::Path>,
  workspace: Option<&std::path::Path>,
) -> String {
  if !enabled && super::script::AVAILABLE {
    return "# Execution environment\nShell is off. Script paths are virtual. Use fs.mounts(); /memory ($WISH_MEMORY) holds persistent notes shared across sessions when granted. Do not store secrets. Relative paths resolve inside /workspace, not the host working directory. Attachments accept $WISH_BLOB_ROOT/$WISH_BLOB_ID_0 etc. Use $WISH_WORKSPACE/file for workspace file links.".into();
  }
  let kind = shell.program.file_name().unwrap_or_default().to_string_lossy();
  let mut text = format!(
    "# Execution environment\nShell type: {kind}\nShell program: {}\nShell arguments: {}\nWorking directory: {}\nEach command starts in this working directory. Existing processes retain their original environment.",
    serde_json::json!(shell.program),
    serde_json::json!(shell.args),
    if workspace == Some(cwd) {
      serde_json::json!("$WISH_WORKSPACE")
    } else {
      serde_json::json!(cwd)
    }
  );
  if workspace.is_some() {
    text.push_str("\nSession workspace: $WISH_WORKSPACE. Keep project files here; this directory is archived and deleted with the session. Use [file]($WISH_WORKSPACE/file) for Markdown links.");
  }
  let names: Vec<_> =
    shell.env.iter().filter(|(_, value)| value.is_some()).map(|(name, _)| name.as_str()).collect();
  if !names.is_empty() {
    text.push_str(&format!("\nPreset environment variables: {}. Values are provided to new commands without being included in these instructions.", names.join(", ")));
  }
  if temp_dir.is_some() {
    text.push_str("\nSession temporary directory: $WISH_TMPDIR. Use \"$WISH_TMPDIR/file\" for scratch files. Its path is fixed for this session; temporary contents may be removed by the operating system.");
  }
  text.push_str("\n$WISH_MEMORY is a persistent directory for plain-text notes shared across sessions. Use as needed; do not store secrets.");
  text.push_str("\nSession-local environment aliases: $WISH_SESSION_ID_0 is this session; $WISH_SESSION_ID_1, ... identify other sessions. $WISH_BLOB_ROOT is this session's blob directory; $WISH_BLOB_ID_0, ... identify files. Number suffixes use uppercase base 36: 0-9, A-Z, 10, 11, ... . Names are stable and never reused. Prefer aliases over raw IDs. Tools accept $NAME or ${NAME} literally; each new shell command receives their current values. Aliases assigned during an already-running command are available to the next command. For Markdown use [file](wish://blob/$WISH_SESSION_ID_0/$WISH_BLOB_ID_0) or [file]($WISH_BLOB_ROOT/$WISH_BLOB_ID_0); #line=N, #page=N and #time=SECONDS work on paths. Linked files keep their original local path for shell access.");

  text
}

/// A tail notice explains the current routes even while the generation keeps its old prefix.
pub fn delivery_notice(previous: ToolSwitches, next: ToolSwitches) -> String {
  let route = |enabled: bool, shell: bool, delivery: ToolDelivery| {
    if !enabled {
      "disabled"
    } else if !shell && super::script::AVAILABLE && delivery == ToolDelivery::Command {
      "Wish command in script"
    } else if shell && delivery == ToolDelivery::Command {
      "Wish command in shell"
    } else {
      "direct tool"
    }
  };
  let mut changes = Vec::new();
  for (name, was, enabled, old_delivery, delivery) in [
    ("blob / wish blob", previous.blob, next.blob, previous.blob_delivery, next.blob_delivery),
    (
      "history / wish history",
      previous.history_search,
      next.history_search,
      previous.history_search_delivery,
      next.history_search_delivery,
    ),
    (
      "session / wish session",
      previous.sessions,
      next.sessions,
      previous.sessions_delivery,
      next.sessions_delivery,
    ),
    (
      "event / wish event",
      previous.event,
      next.event,
      previous.event_delivery,
      next.event_delivery,
    ),
    ("task", previous.shell, next.shell, previous.task_delivery, next.task_delivery),
    (
      "image extensions / wish extension",
      previous.image_generate,
      next.image_generate,
      previous.image_generate_delivery,
      next.image_generate_delivery,
    ),
    (
      "web fetch extensions / wish extension",
      previous.web_fetch,
      next.web_fetch,
      previous.web_fetch_delivery,
      next.web_fetch_delivery,
    ),
    (
      "web search extensions / wish extension",
      previous.web_search,
      next.web_search,
      previous.web_search_delivery,
      next.web_search_delivery,
    ),
    (
      "browser / wish browser",
      previous.browser,
      next.browser,
      previous.browser_delivery,
      next.browser_delivery,
    ),
    (
      "ask_user / wish askuser",
      previous.ask_user,
      next.ask_user,
      previous.ask_user_delivery,
      next.ask_user_delivery,
    ),
  ] {
    let old = route(was, previous.shell, old_delivery);
    let new = route(enabled, next.shell, delivery);
    if old != new {
      changes.push(format!("{name}: {old} -> {new}"));
    }
  }
  if previous.shell != next.shell && super::script::AVAILABLE {
    changes.push(format!(
      "script: {}",
      if next.shell { "disabled" } else { "enabled; use wish.commands() and wish.help(name)" }
    ));
  }
  if previous.script_permissions != next.script_permissions && !next.shell {
    changes.push("Script permissions changed; check fs.mounts() and wish.commands()".into());
    for (name, old, new) in [
      ("mcp", previous.script_permissions.mcp, next.script_permissions.mcp),
      ("skill", previous.script_permissions.skills, next.script_permissions.skills),
    ] {
      if old != new {
        changes.push(format!("{name} in script: {}", if new { "enabled" } else { "disabled" }));
      }
    }
  }
  for (name, was, enabled) in [
    ("shell", previous.shell, next.shell),
    ("wish mcp", previous.mcp, next.mcp),
    ("wish skill", previous.skills, next.skills),
  ] {
    if was != enabled {
      changes.push(format!("{name}: {}", if enabled { "enabled" } else { "disabled" }));
    }
  }
  format!(
    "Tool availability changed. Follow these settings for subsequent calls, even if the initial instructions or retained tool definitions describe an earlier route:\n{}\nUse `wish <command> --help` in Shell or `wish.help(name)` in script. The next generation will use updated initial instructions and tool definitions.",
    changes.join("\n")
  ) + &extension_instructions(next)
}
