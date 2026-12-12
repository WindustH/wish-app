//! Recover a removed checkout without losing the session or silently changing its environment.
use super::SessionSlot;
use crate::application::{
  error::{ApplicationError, blocking},
  workspace,
};
use std::{io::ErrorKind, path::PathBuf, sync::Arc};

impl SessionSlot {
  /// Called before model turns and process starts, and while reopening a stored session.
  /// Serializes with explicit cwd changes; only one caller publishes the migration notice.
  pub(crate) async fn ensure_working_directory(self: &Arc<Self>) -> Result<bool, ApplicationError> {
    let desc = self.get_descriptor();
    let app = self.app.upgrade().ok_or_else(ApplicationError::shutting_down)?;
    if desc.has_workspace && desc.cwd == app.data_dir.workspace(&desc.id) {
      // Never recreate a directory after a concurrent archive has detached it.
      let slot = self.clone();
      let _update = self.update_lock.clone().lock_owned().await;
      blocking(move || {
        slot.require_live()?;
        if slot.get_descriptor().cwd == desc.cwd {
          workspace::ensure(&app.data_dir, &desc.id, true)?;
        }
        Ok(())
      })
      .await?;
      return Ok(false);
    }
    let cwd = desc.cwd;
    match tokio::fs::metadata(&cwd).await {
      Ok(metadata) if metadata.is_dir() => return Ok(false),
      Ok(_) => {}
      Err(error) if error.kind() == ErrorKind::NotFound => {}
      Err(error) => {
        return Err(ApplicationError::invalid(format!(
          "cannot access session working directory {}: {error}",
          cwd.display()
        )));
      }
    }
    // Do not hold the config lock while waiting for session mutations or filesystem work.
    let fallback = app.config_file.lock().await.config.defaults.cwd.clone();
    let slot = self.clone();
    let _update = self.update_lock.clone().lock_owned().await;
    blocking(move || {
      slot.require_live()?;
      let previous = slot.get_descriptor().cwd;
      match std::fs::metadata(&previous) {
        Ok(metadata) if metadata.is_dir() => return Ok(false),
        Ok(_) => {}
        Err(error) if error.kind() == ErrorKind::NotFound => {}
        Err(error) => return Err(ApplicationError::invalid(error.to_string())),
      }
      let automatic = workspace::auto(&fallback);
      let next = if automatic {
        let desc = slot.get_descriptor();
        workspace::ensure(&app.data_dir, &desc.id, desc.has_workspace)?
      } else {
        std::fs::canonicalize(&fallback)
          .ok()
          .filter(|path| path.is_dir())
          .ok_or_else(|| ApplicationError::invalid(format!(
            "session working directory {} no longer exists as a directory; default working directory {} is also unavailable. Set an existing working directory in session settings",
            previous.display(), fallback.display()
          )))?
      };
      let notice = format!(
        "The session working directory {} no longer exists as a directory. The current working directory has been migrated to the default working directory {}. Use the new directory for subsequent commands.",
        serde_json::json!(previous), if automatic { serde_json::json!("$WISH_WORKSPACE") } else { serde_json::json!(next) }
      );
      slot.apply_working_directory(next, Some(notice), automatic)?;
      Ok(true)
    }).await
  }

  pub fn set_working_directory(&self, cwd: PathBuf) -> Result<(), ApplicationError> {
    if workspace::auto(&cwd) {
      let app = self.app.upgrade().ok_or_else(ApplicationError::shutting_down)?;
      let desc = self.get_descriptor();
      let path = workspace::ensure(&app.data_dir, &desc.id, desc.has_workspace)?;
      return self.apply_working_directory(path, None, true);
    }
    let cwd =
      std::fs::canonicalize(cwd).map_err(|error| ApplicationError::invalid(error.to_string()))?;
    if !cwd.is_dir() {
      return Err(ApplicationError::invalid("cwd must be a directory"));
    }
    self.apply_working_directory(cwd, None, false)
  }

  fn apply_working_directory(
    &self,
    cwd: PathBuf,
    notice: Option<String>,
    automatic: bool,
  ) -> Result<(), ApplicationError> {
    if self.get_descriptor().cwd == cwd {
      return Ok(());
    }
    self.edit_descriptor(None, |descriptor| {
      descriptor.cwd = cwd.clone();
      descriptor.has_workspace |= automatic;
      Ok(())
    })?;
    if automatic {
      self.aliases.set_workspace(&cwd);
    }
    self.tools.update_working_directory(cwd.clone());
    if let Some(notice) = notice {
      let text = crate::application::instructions::environment_instruction(
        self.get_descriptor().tools.shell,
        &self.effective_shell.read().unwrap(),
        &cwd,
        self.get_descriptor().temp_dir.as_deref(),
        self.aliases.workspace().as_deref(),
      );
      self.sender.enqueue_instruction_update(
        "wish_environment".into(),
        text.clone(),
        format!("{notice}\n{text}"),
      )?;
      let _ = self.events.send(serde_json::json!({"type":"history_changed"}));
      Ok(())
    } else {
      self.environment_notice(&self.effective_shell.read().unwrap(), &cwd)
    }
  }
}
