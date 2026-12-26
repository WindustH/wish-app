//! Builds and persists the application agent instructions for each generation.
use super::capabilities::{ToolDelivery, ToolSwitches};
use crate::capability::Capability;
use crate::protocol::{ContentBlock, Message};

/// Keep only the session's entry points here. Full schemas belong in tool definitions.
pub fn agent_instructions(switches: ToolSwitches) -> String {
  let mut sections = Vec::new();
  if switches.shell {
    let mut commands = vec!["# Wish commands", "`wish docs` — offline manual"];
    if switches.mcp {
      commands.push("`wish mcp` — MCP services");
    }
    if switches.skills {
      commands.push("`wish skill` — find/read skills");
    }
    for capability in Capability::ALL {
      if switches.enabled(capability)
        && switches.delivery(capability) == ToolDelivery::Command
        && let Some(instruction) = capability.command_instruction()
      {
        commands.push(instruction);
      }
    }
    if has_service_commands(&switches) {
      commands.push("Service selection: `wish <command> list`, `inspect TOOL`, `--service ID`.");
    }
    commands.push("Usage: `wish <command> --help`");
    sections.push(commands.join("\n"));
  } else if switches.enabled(Capability::Script) {
    let mut text = String::from(
      "# Script environment\n`wish.commands()`, `wish.help(name)`, `await wish.call(name, args)`",
    );
    for (capability, example) in [
      (
        Capability::Elicit,
        "elicit {action} — build an interactive preference document with the user. When intent is vague, use branching questions to clarify what they want. Plan multiple paths ahead. Choices are relative preferences, not instructions.",
      ),
      (Capability::WebSearch, "web_search {query}"),
      (Capability::WebFetch, "web_fetch {url}"),
      (Capability::ImageGenerate, "image_generate {prompt, reference_images?}"),
      (
        Capability::AudioGenerate,
        "audio_generate {prompt, seconds} — ChatGPT Sound. Never resubmit an unknown outcome.",
      ),
    ] {
      if switches.enabled(capability) && !switches.advertised(capability) {
        text.push('\n');
        text.push_str(example);
      }
    }
    if has_service_commands(&switches) {
      text.push_str("\nOptional service: ID. Find IDs via wish.call('extension_tools', {action:'search', tags:[tag]}).");
    }
    sections.push(text);
  } else {
    sections.push("# Wish tools\nShell and JavaScript unavailable.".into());
  }
  if switches.library {
    let path = if switches.shell { "/absolute/path/file" } else { "$WISH_WORKSPACE/file" };
    let mut links = format!(
      "# File references\nMarkdown: `[label]({path})` or `[label](wish://resource/$WISH_SESSION_ID_0/$WISH_RESOURCE_ID_0)`. URL-encode reserved characters in paths. Append one of #line=42, #page=3 (1-based) or #time=12.5 (seconds); resource URLs use #line=42, ?page=3 or ?time=12.5."
    );
    if !switches.shell {
      links.push_str(" Library commands: list, show, mention by ID only.");
    }
    sections.push(links);
  }
  let direct = direct_extensions(&switches);
  if !direct.is_empty() {
    sections.push(direct);
  }
  sections.join("\n\n")
}

fn has_service_commands(switches: &ToolSwitches) -> bool {
  [
    Capability::WebSearch,
    Capability::WebFetch,
    Capability::ImageGenerate,
    Capability::AudioGenerate,
  ]
  .into_iter()
  .any(|c| switches.enabled(c) && !switches.advertised(c))
}
fn direct_extensions(switches: &ToolSwitches) -> String {
  let tags = [
    (Capability::WebSearch, "search"),
    (Capability::WebFetch, "fetch"),
    (Capability::ImageGenerate, "image"),
    (Capability::AudioGenerate, "audio"),
  ]
  .into_iter()
  .filter_map(|(c, tag)| switches.advertised(c).then_some(tag))
  .collect::<Vec<_>>();
  if tags.is_empty() {
    String::new()
  } else {
    format!("`extension_tools` tags: {}.", tags.join(", "))
  }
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
    return "# Execution environment\nShell is off. `fs.mounts()` lists grants. Relative paths use /workspace (session-private). Attachments: $WISH_RESOURCE_ROOT/$WISH_RESOURCE_ID_0.".into();
  }
  let kind = shell.program.file_name().unwrap_or_default().to_string_lossy();
  let mut text = format!(
    "# Execution environment\nShell type: {kind} ({} {})\nWorking directory: {}",
    serde_json::json!(shell.program),
    serde_json::json!(shell.args),
    if workspace == Some(cwd) {
      serde_json::json!("$WISH_WORKSPACE")
    } else {
      serde_json::json!(cwd)
    }
  );
  if workspace.is_some() {
    text.push_str("\n$WISH_WORKSPACE: private project files; archived/deleted with the session.");
  }
  let names: Vec<_> =
    shell.env.iter().filter(|(_, value)| value.is_some()).map(|(name, _)| name.as_str()).collect();
  if !names.is_empty() {
    text.push_str(&format!("\nPreset variables: {}", names.join(", ")));
  }
  if temp_dir.is_some() {
    text.push_str("\n$WISH_TMPDIR: scratch files.");
  }
  text.push_str("\nPrefer aliases: $WISH_SESSION_ID_0 (this session), $WISH_SESSION_ID_1, … (others), $WISH_RESOURCE_ROOT/$WISH_RESOURCE_ID_0 (session files). Suffixes are base 36. Tools accept literal $NAME or ${NAME}; new aliases reach the next shell command.");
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
    ("context", previous.context, next.context, ToolDelivery::Tool, ToolDelivery::Tool),
    (
      "library / wish library",
      previous.library,
      next.library,
      previous.library_delivery,
      next.library_delivery,
    ),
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
    ("task", previous.shell, next.shell, previous.task_delivery, next.task_delivery),
    (
      "image_generate / wish image_generate",
      previous.image_generate,
      next.image_generate,
      previous.image_generate_delivery,
      next.image_generate_delivery,
    ),
    (
      "Sound / wish audio_generate",
      previous.sound,
      next.sound,
      previous.sound_delivery,
      next.sound_delivery,
    ),
    (
      "web_fetch / wish web_fetch",
      previous.web_fetch,
      next.web_fetch,
      previous.web_fetch_delivery,
      next.web_fetch_delivery,
    ),
    (
      "web_search / wish web_search",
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
      "elicit / wish elicit",
      previous.elicit,
      next.elicit,
      previous.elicit_delivery,
      next.elicit_delivery,
    ),
    (
      "ask_user / wish ask_user",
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
  if next.shell
    && next.library
    && next.library_delivery == ToolDelivery::Command
    && (!previous.shell || !previous.library || previous.library_delivery != next.library_delivery)
    && let Some(help) = Capability::Library.command_instruction()
  {
    changes.push(help.into());
  }
  let direct = direct_extensions(&next);
  if !direct.is_empty() {
    changes.push(direct);
  }
  format!(
    "Tool availability changed. Follow these settings instead of earlier routes:\n{}",
    changes.join("\n")
  )
}
