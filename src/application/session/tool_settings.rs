//! Effective tool catalog, delivery changes and shell environment updates.
use super::{SessionSlot, ToolChanges};
use crate::{
  application::{
    config::{ProxyConfig, ShellSettings},
    error::ApplicationError,
  },
  capability::Capability,
  session::SessionConfig,
  task::ShellCommand,
};
use serde_json::json;

impl SessionSlot {
  /// The session config with the tool list its switches give it. A tool the config names that the
  /// session could not run is refused.
  pub fn configure_tools(
    &self,
    mut config: SessionConfig,
  ) -> Result<SessionConfig, ApplicationError> {
    const RETIRED_TOOLS: &[&str] = &["history_search", "view_image"];
    config.tools.retain(|tool| !RETIRED_TOOLS.contains(&tool.name.as_str()));
    let switches = self.descriptor.read().unwrap().tools.clone();
    if let Some(tool) = config.tools.iter().find(|tool| !switches.allow(&tool.name)) {
      return Err(ApplicationError::invalid(format!("no executor for tool {}", tool.name)));
    }
    let previous_tools = std::mem::take(&mut config.tools);
    for capability in Capability::ALL {
      if switches.advertised(capability) {
        config.tools.extend(
          self
            .tools
            .specifications(capability, crate::application::capabilities::ToolDelivery::Tool),
        );
      }
    }
    // Preserve the active definition order and command-backed definitions until a generation
    // switch. Disabled capabilities are removed immediately by the caller's cleared target list.
    let mut ordered = Vec::new();
    for previous in previous_tools {
      if let Some(index) = config.tools.iter().position(|tool| tool.name == previous.name) {
        ordered.push(config.tools.remove(index));
      } else if Capability::from_tool(&previous.name).is_some_and(Capability::command_backed)
        && switches.allow(&previous.name)
        && !switches.enabled(Capability::Script)
      {
        ordered.push(previous);
      }
    }
    ordered.append(&mut config.tools);
    config.tools = ordered;
    Ok(config)
  }
  /// Turns optional tools on or off; the caller then reinstalls the session's tool list.
  pub async fn switch_tools(&self, changes: ToolChanges) -> Result<(), ApplicationError> {
    let previous = self.descriptor.read().unwrap().tools.clone();
    let next = previous.apply_changes(&changes);
    self.tools.switch(next.clone()).await?;
    self.descriptor.write().unwrap().tools = next.clone();
    if previous.mcp
      && !next.mcp
      && let Some(app) = self.app.upgrade()
    {
      app.mcp.close_session(&self.get_descriptor().id);
    }
    Ok(())
  }
  pub(super) fn environment_notice(
    &self,
    shell: &ShellCommand,
    cwd: &std::path::Path,
  ) -> Result<(), ApplicationError> {
    let text = crate::application::instructions::environment_instruction(
      self.get_descriptor().tools.shell,
      shell,
      cwd,
      self.get_descriptor().temp_dir.as_deref(),
      self.aliases.workspace().as_deref(),
    );
    self.sender.enqueue_instruction_update(
      "wish_environment".into(),
      text.clone(),
      format!("Execution environment changed. Use these settings for subsequent commands:\n{text}"),
    )?;
    let _ = self.events.send(json!({"type":"history_changed"}));
    Ok(())
  }
  /// Sessions following global settings (or just its network proxy) get a tail notice, never a
  /// rewritten active prefix. A session's explicit environment stays independent.
  pub fn follow_global_shell(&self, global: &ShellCommand, proxy: &ProxyConfig) {
    let own = self.get_descriptor().shell_override;
    let next = match own {
      Some(settings) if settings.use_network_proxy => match settings.resolve(proxy) {
        Ok(shell) => shell,
        Err(error) => {
          eprintln!("shell environment update: {error}");
          return;
        }
      },
      Some(_) => return,
      None => global.clone(),
    };
    let previous = self.effective_shell.read().unwrap().clone();
    if previous != next {
      let cwd = self.get_descriptor().cwd;
      if let Err(error) = self.environment_notice(&next, &cwd) {
        eprintln!("shell environment notice: {error}");
        return;
      }
      *self.effective_shell.write().unwrap() = next;
    }
  }
  /// Gives this session its own shell; only new commands use it.
  pub fn set_shell(
    &self,
    settings: Option<ShellSettings>,
    global: &ShellCommand,
    proxy: &ProxyConfig,
  ) -> Result<(), ApplicationError> {
    let next = match &settings {
      Some(settings) => settings.resolve(proxy)?,
      None => global.clone(),
    };
    let previous = self.effective_shell.read().unwrap().clone();
    self.edit_descriptor(None, |descriptor| {
      descriptor.shell_override = settings;
      Ok(())
    })?;
    if previous != next {
      self.environment_notice(&next, &self.get_descriptor().cwd)?;
    }
    *self.effective_shell.write().unwrap() = next;
    Ok(())
  }
}
