//! The built-in tools of a session: which optional ones it has (its switches), the executor that
//! runs them, and the shell its commands run under.
mod extensions;
mod perception;
mod services;
use super::{SessionSlot, ToolSwitches};
use crate::application::capabilities::ToolDelivery;
use crate::application::error::{ApplicationError, blocking};
use crate::capability::Capability;
use crate::{
  executor::{ExecutionControl, tool::ToolExecutor},
  session::{Session, ToolCall, ToolOutcome},
  task::TaskConfig,
  tool::{
    ask_user::AskUserTool, history::HistoryTools, perceive, shell::ShellTool,
    web_search::SearchService,
  },
};
use serde_json::json;
use std::collections::HashMap;
use std::sync::{
  Arc, Mutex, Weak,
  atomic::{AtomicBool, Ordering},
};

/// Bytes remain protected until their ImageRef is committed either to a tool
/// batch or, for detached work, to the input queue.
pub(crate) type ResourcePublication = Arc<tokio::sync::OwnedRwLockReadGuard<()>>;
pub(crate) struct PublishedOutcome {
  pub outcome: ToolOutcome,
  pub publication: Option<ResourcePublication>,
}
impl From<ToolOutcome> for PublishedOutcome {
  fn from(outcome: ToolOutcome) -> Self {
    Self { outcome, publication: None }
  }
}

pub struct SessionTools {
  pub background: crate::application::background_tools::BackgroundTools,
  /// Initialized lazily on the first shell, task, terminal, or recovery operation, and kept
  /// while the shell is switched off so background commands finish and report as usual.
  tasks: tokio::sync::OnceCell<crate::task::TaskManager>,
  shell_config: TaskConfig,
  shell_on: AtomicBool,
  ask_user_on: AtomicBool,
  pub browser: crate::application::browser::Room,
  pub ask_user: AskUserTool,
  web_search_on: AtomicBool,
  web_fetch_on: AtomicBool,
  image_generate_on: AtomicBool,
  sound_on: AtomicBool,
  image_generate: crate::tool::image_generate::Backend,
  pub web_fetch: crate::application::fetch::reader::PageReader,
  pub web_search: SearchService,
  pub history: HistoryTools,
  history_on: AtomicBool,
  slot: Weak<SessionSlot>,
  pub(crate) context: crate::application::context::Edits,
  publications: Mutex<HashMap<String, ResourcePublication>>,
}
impl SessionTools {
  pub(crate) fn resolve_command(&self, call: &mut ToolCall) -> Result<(), String> {
    if let Some(c) = Capability::from_command(&call.name)
      && matches!(
        c,
        Capability::WebSearch
          | Capability::WebFetch
          | Capability::ImageGenerate
          | Capability::AudioGenerate
      )
      && crate::extensions::catalog::find(&call.name).is_none()
    {
      let listing = services::listing(&self.slot, c)?;
      crate::application::shortcuts::resolve(call, c, listing)?;
    }
    Ok(())
  }
  pub(crate) fn specifications(
    &self,
    capability: Capability,
    delivery: ToolDelivery,
  ) -> Vec<crate::protocol::Tool> {
    match capability {
      Capability::Context => vec![crate::application::context::specification()],
      Capability::Script => vec![crate::application::script::specification()],
      Capability::History => self.history.get_specifications(),
      Capability::Perceive => vec![perceive::specification()],
      Capability::Library => vec![crate::application::library_tool::specification()],
      Capability::Sessions => vec![crate::application::session_access::specification()],
      Capability::Task => vec![crate::application::task_access::specification()],
      Capability::Shell => {
        self.shell_on.load(Ordering::Acquire).then(ShellTool::specifications).unwrap_or_default()
      }
      Capability::Browser => vec![crate::application::browser::specification()],
      Capability::Elicit => vec![crate::application::elicit::specification()],
      Capability::AskUser => vec![self.ask_user.get_specification()],
      Capability::ExtensionDiscovery => vec![extensions::specification(delivery)],
      Capability::WebFetch
      | Capability::WebSearch
      | Capability::ImageGenerate
      | Capability::AudioGenerate => Vec::new(),
    }
  }

  pub fn new(
    slot: Weak<SessionSlot>,
    shell_config: TaskConfig,
    session: &Session,
    session_id: &str,
  ) -> Self {
    let web_fetch =
      services::make_fetch(slot.clone(), session_id, shell_config.capture_dir.join("web-fetch"));
    Self {
      background: Default::default(),
      tasks: tokio::sync::OnceCell::new(),
      shell_config,
      shell_on: AtomicBool::new(false),
      ask_user_on: AtomicBool::new(false),
      browser: Default::default(),
      ask_user: AskUserTool::new(questions_changed(slot.clone())),
      web_search_on: AtomicBool::new(false),
      web_fetch_on: AtomicBool::new(false),
      image_generate_on: AtomicBool::new(false),
      sound_on: AtomicBool::new(false),
      image_generate: services::make_image_generate(slot.clone()),
      web_fetch,
      web_search: SearchService::new(services::search_backend(slot.clone()), session_id.to_owned()),
      history: HistoryTools::new(session),
      history_on: AtomicBool::new(true),
      slot,
      context: Default::default(),
      publications: Mutex::new(HashMap::new()),
    }
  }
  pub(crate) async fn execute_published(
    &self,
    call: &ToolCall,
    control: &ExecutionControl,
  ) -> PublishedOutcome {
    if matches!(call.name.as_str(), "script" | "context") {
      let Some(slot) = self.slot.upgrade() else {
        return ToolOutcome::Failed("closed".into()).into();
      };
      let outcome = Box::pin(crate::application::script::run(slot.clone(), call, control)).await;
      return crate::application::env_aliases::shorten_outcome(
        &slot.aliases,
        &slot.management,
        outcome,
      )
      .await
      .into();
    }
    let publication = if Capability::from_tool(&call.name) == Some(Capability::Perceive)
      || (call.name == "browser" && call.arguments["action"] == "screenshot")
    {
      let Some(slot) = self.slot.upgrade() else {
        return ToolOutcome::Failed("the session is closed".into()).into();
      };
      let guard = slot.resource_publication.clone().read_owned().await;
      if let Err(error) = slot.require_live() {
        return ToolOutcome::Failed(error.to_string()).into();
      }
      Some(Arc::new(guard))
    } else {
      None
    };
    let mut outcome = self.execute_inner(call, control, publication.clone()).await;
    if let Some(slot) = self.slot.upgrade() {
      outcome =
        crate::application::env_aliases::shorten_outcome(&slot.aliases, &slot.management, outcome)
          .await;
    }
    crate::tool::task_output::compact_display(&call.name, &mut outcome);
    PublishedOutcome { outcome, publication }
  }
  fn retain_publication(&self, call: &ToolCall, result: PublishedOutcome) -> ToolOutcome {
    if matches!(result.outcome, ToolOutcome::SuccessWithInput { .. })
      && let Some(guard) = result.publication
    {
      self.publications.lock().unwrap().insert(call.call_id.clone(), guard);
    }
    result.outcome
  }
  pub(super) fn published(&self, call: &ToolCall) {
    self.publications.lock().unwrap().remove(&call.call_id);
  }
  pub(super) fn clear_publications(&self) {
    self.context.discard();
    self.publications.lock().unwrap().clear();
  }
  pub fn tasks(&self) -> Option<&crate::task::TaskManager> {
    self.tasks.get()
  }
  pub(super) fn update_working_directory(&self, cwd: std::path::PathBuf) {
    *self.shell_config.cwd.write().unwrap() = cwd;
  }
  pub async fn task_manager(&self) -> Result<&crate::task::TaskManager, ApplicationError> {
    self
      .tasks
      .get_or_try_init(|| crate::task::TaskManager::new(self.shell_config.clone()))
      .await
      .map_err(|_| ApplicationError::shell_start_failed())
  }
  /// Applies the session's tool switches without eagerly loading historical shell tasks.
  pub async fn switch(&self, switches: ToolSwitches) -> Result<(), ApplicationError> {
    self.browser.configure(switches.browser, switches.shell).await;
    self.history_on.store(switches.history_search, Ordering::Release);
    self.shell_on.store(switches.shell, Ordering::Release);
    self.ask_user_on.store(switches.ask_user, Ordering::Release);
    self.web_search_on.store(switches.web_search, Ordering::Release);
    self.web_fetch_on.store(switches.web_fetch, Ordering::Release);
    self.image_generate_on.store(switches.image_generate, Ordering::Release);
    self.sound_on.store(switches.sound, Ordering::Release);
    Ok(())
  }
  async fn execute_shell(&self, call: &ToolCall, control: &ExecutionControl) -> ToolOutcome {
    if !self.shell_on.load(Ordering::Acquire) {
      return ToolOutcome::Failed("shell is not enabled for this session".into());
    }
    let Some(slot) = self.slot.upgrade() else {
      return ToolOutcome::Failed("the session is closed".into());
    };
    if let Err(error) = slot.ensure_working_directory().await {
      return ToolOutcome::Failed(error.to_string());
    }
    let shell = match self.task_manager().await {
      Ok(tasks) => ShellTool::from_tasks(tasks.clone()),
      Err(error) => return ToolOutcome::Failed(error.to_string()),
    };
    let epoch = Some(slot.get_schedule_epoch());
    let outcome = shell.execute(call, control).await;
    if let ToolOutcome::Success(output)
    | ToolOutcome::SuccessWithMetadata { output, .. }
    | ToolOutcome::Report { output, failed: false, .. } = &outcome
    {
      self.notify_background(output, call.arguments["command"].clone(), epoch).await;
    }
    outcome
  }
  pub async fn notify_background(
    &self,
    output: &serde_json::Value,
    command: serde_json::Value,
    epoch: Option<u64>,
  ) {
    if output["process"]["status"] != "running" && output["return_reason"] != "backgrounded" {
      return;
    }
    let Some(shell) = self.tasks.get() else { return };
    let Some(id) = output["execution_id"].as_str() else { return };
    if !shell.claim_notification(id) {
      return;
    }
    let Some(app) = self.slot.upgrade().and_then(|slot| slot.app.upgrade()) else { return };
    let Some(session) = self.slot.upgrade() else { return };
    let sender = session.sender.clone();
    let marker = json!({"type":"background_execution_started","id":id,"command":command});
    if let Err(error) = blocking(move || Ok(sender.record_application_event(marker)?)).await {
      eprintln!("background shell transfer journal: {error}");
      // Still supervise and deliver the live result; do not silently abandon the running task.
    }
    // A command left running in the background reports its end as a message, which starts a run
    // unless the session was interrupted since this one began.
    let (shell, id, slot, command) = (shell.clone(), id.to_owned(), self.slot.clone(), command);
    let owner = app.clone();
    app.lifecycle.while_open(|| {
      app.lifecycle.tasks.spawn(async move {
        let result = tokio::select! {
          _ = owner.lifecycle.stop.cancelled() => return,
          result = shell.wait_for_completion(&id) => result,
        };
        let result = match result {
          Ok(result) => result,
          Err(error) => json!({"execution_id":id,"error":error.to_string()}),
        };
        let Some(slot) = slot.upgrade().filter(|slot| slot.require_live().is_ok()) else { return };
        let edits = shell.show(&id).ok().map(|task| task["edits"].clone());
        if let Err(error) =
          crate::application::background_tools::finish_shell(&slot, &id, command, result, edits)
            .await
        {
          eprintln!("background notification: {error}");
          return;
        }
        let _ = slot.events.send(json!({"type":"history_changed"}));
        if slot.require_live().is_ok() {
          slot.announce_change();
          if epoch == Some(slot.get_schedule_epoch()) && !owner.lifecycle.stop.is_cancelled() {
            slot.schedule(&owner);
          }
        }
      })
    });
  }
}
/// Publishes the session's open questions whenever they change: its index record and a change
/// notice.
fn questions_changed(slot: Weak<SessionSlot>) -> impl Fn() + Send + Sync + 'static {
  move || {
    let Some(slot) = slot.upgrade() else { return };
    // A command trace may have reached the client before the form was registered.
    let _ = slot.events.send(json!({"type":"history_changed"}));
    let Some(app) = slot.app.upgrade() else { return };
    let tasks = slot.tasks.clone();
    app.lifecycle.while_open(|| {
      tasks.spawn(async move {
        if let Err(error) = blocking(move || slot.persist_index()).await {
          eprintln!("persisting question status failed: {error}");
        }
      })
    });
  }
}
impl ToolExecutor for SessionTools {
  fn accepts_unadvertised_call(&self, name: &str) -> bool {
    // Recognize the route here; execute checks permissions and gives a specific disabled error.
    Capability::from_tool(name).is_some_and(Capability::command_backed)
  }

  async fn execute_with_input(
    &self,
    call: &ToolCall,
    control: &ExecutionControl,
    input: Option<crate::executor::tool::ToolInput>,
  ) -> ToolOutcome {
    if let Some(slot) = self.slot.upgrade() {
      slot.preview_instruction(call);
    }
    let named = match self.model_extension(call) {
      Ok(named) => named,
      Err(error) => return ToolOutcome::Failed(error),
    };
    let call = named.as_ref().unwrap_or(call);
    if matches!(call.name.as_str(), "shell" | "shell_edit") {
      if !self.shell_on.load(Ordering::Acquire) {
        return ToolOutcome::Failed("shell is not enabled for this session".into());
      }
      let Some(slot) = self.slot.upgrade() else {
        return ToolOutcome::Failed("session is closed".into());
      };
      if input.is_none()
        && let Err(error) = slot.ensure_working_directory().await
      {
        return ToolOutcome::Failed(error.to_string());
      }
      let (tasks, mut preview) = match self.task_manager().await {
        Ok(tasks) => tasks.with_preview(),
        Err(error) => return ToolOutcome::Failed(error.to_string()),
      };
      let shell = ShellTool::from_tasks(tasks);
      let epoch = Some(slot.get_schedule_epoch());
      let execution = shell.execute_with_input(call, control, input);
      tokio::pin!(execution);
      // Never restart the foreground wait (including its timeout and input
      // grace) to send a preview. No timer runs while the pipe is quiet.
      let display = async {
        while preview.changed().await.is_ok() {
          let bytes = preview.borrow_and_update().clone();
          slot.preview_output(call, crate::task::TaskManager::preview_text(&bytes));
          tokio::time::sleep(std::time::Duration::from_millis(150)).await;
        }
      };
      let outcome = tokio::select! {
        biased;
        outcome = &mut execution => outcome,
        _ = display => execution.await,
      };
      drop(preview);
      if let ToolOutcome::Report { output, .. } = &outcome {
        self.notify_background(output, call.arguments["command"].clone(), epoch).await;
      }
      let mut outcome =
        crate::application::env_aliases::shorten_outcome(&slot.aliases, &slot.management, outcome)
          .await;
      crate::tool::task_output::compact_display(&call.name, &mut outcome);
      return outcome;
    }
    // A pending edit belongs to this tool batch. Never detach a context worker.
    let Some(input) = input.filter(|_| call.name != "context") else {
      return self.retain_publication(call, self.execute_published(call, control).await);
    };
    let Some(slot) = self.slot.upgrade() else {
      return ToolOutcome::Failed("session is closed".into());
    };
    let result = self.background.execute(slot, call, control, input).await;
    self.retain_publication(call, result)
  }

  async fn execute(&self, call: &ToolCall, control: &ExecutionControl) -> ToolOutcome {
    self.execute_published(call, control).await.outcome
  }
}
impl SessionTools {
  /// Deliberately bypass the script entrypoint: command dispatch is not recursive.
  pub(crate) async fn execute_command(
    &self,
    call: &ToolCall,
    control: &ExecutionControl,
  ) -> ToolOutcome {
    let publication = if call.name == "browser" && call.arguments["action"] == "screenshot" {
      let Some(slot) = self.slot.upgrade() else { return ToolOutcome::Failed("closed".into()) };
      Some(Arc::new(slot.resource_publication.clone().read_owned().await))
    } else {
      None
    };
    self.execute_inner(call, control, publication).await
  }
  async fn execute_inner(
    &self,
    call: &ToolCall,
    control: &ExecutionControl,
    publication: Option<ResourcePublication>,
  ) -> ToolOutcome {
    if crate::extensions::catalog::is_tool(&call.name) {
      return self.execute_extension(call, control).await;
    }
    match Capability::from_tool(&call.name) {
      Some(Capability::Perceive) => self.perceive(call, control, publication).await,
      Some(Capability::Library) => {
        let Some(slot) = self.slot.upgrade() else {
          return ToolOutcome::Failed("session is closed".into());
        };
        let Some(app) = slot.app.upgrade() else {
          return ToolOutcome::Failed("server is closed".into());
        };
        let request = match crate::application::library_tool::parse_request(&call.arguments) {
          Ok(request) => request,
          Err(error) => return ToolOutcome::Failed(error.to_string()),
        };
        match control
          .run_until_cancelled(Box::pin(crate::application::library_tool::execute(
            &app, slot, request,
          )))
          .await
        {
          Some(Ok(output)) => ToolOutcome::Success(output),
          Some(Err(error)) => ToolOutcome::Failed(error.to_string()),
          None => ToolOutcome::Cancelled,
        }
      }
      Some(Capability::Sessions) => {
        let Some(slot) = self.slot.upgrade() else {
          return ToolOutcome::Failed("session is closed".into());
        };
        let Some(app) = slot.app.upgrade() else {
          return ToolOutcome::Failed("server is closed".into());
        };
        let request = match crate::application::session_access::parse_request(&call.arguments) {
          Ok(request) => request,
          Err(error) => return ToolOutcome::Failed(error.to_string()),
        };
        match control
          .run_until_cancelled(Box::pin(crate::application::session_access::execute(
            app, slot, request,
          )))
          .await
        {
          Some(Ok(output)) => ToolOutcome::Success(output),
          Some(Err(error)) => ToolOutcome::Failed(error.to_string()),
          None => ToolOutcome::Cancelled,
        }
      }
      Some(Capability::Task) => {
        let Some(slot) = self.slot.upgrade() else {
          return ToolOutcome::Failed("session is closed".into());
        };
        let Some(app) = slot.app.upgrade() else {
          return ToolOutcome::Failed("server is closed".into());
        };
        let request = match crate::application::task_access::parse_request(&call.arguments) {
          Ok(request) => request,
          Err(error) => return ToolOutcome::Failed(error.to_string()),
        };
        let list = matches!(request, crate::application::task_access::TaskRequest::List { .. });
        match control
          .run_until_cancelled(Box::pin(crate::application::task_access::execute(
            &app, slot, request, false,
          )))
          .await
        {
          // Lists are already model-facing tables, not process reports.
          Some(Ok(output)) if list => ToolOutcome::Success(output),
          Some(Ok(output)) => ToolOutcome::Report {
            text: crate::tool::task_output::render(&output, false),
            output,
            metadata: serde_json::Value::Null,
            failed: false,
          },
          Some(Err(error)) => ToolOutcome::Failed(error.to_string()),
          None => ToolOutcome::Cancelled,
        }
      }
      Some(Capability::Browser) => {
        let Some(slot) = self.slot.upgrade() else {
          return ToolOutcome::Failed("session closed".into());
        };
        match control
          .run_until_cancelled(Box::pin(crate::application::browser::execute(
            &slot,
            &call.arguments,
            publication,
          )))
          .await
        {
          Some(Ok(out)) => out,
          Some(Err(err)) => ToolOutcome::Failed(err.to_string()),
          None => ToolOutcome::Cancelled,
        }
      }
      Some(Capability::Elicit) => {
        let Some(slot) = self.slot.upgrade() else {
          return ToolOutcome::Failed("session is closed".into());
        };
        match Box::pin(crate::application::elicit::execute(slot, call.arguments.clone(), false))
          .await
        {
          Ok(output) => ToolOutcome::Success(output),
          Err(e) => ToolOutcome::Failed(e.public_message().to_owned()),
        }
      }
      Some(Capability::AskUser) => {
        if !self.ask_user_on.load(Ordering::Acquire) {
          return ToolOutcome::Failed("ask_user is not enabled for this session".into());
        }
        self.ask_user.execute(call, control).await
      }
      Some(
        Capability::ImageGenerate
        | Capability::AudioGenerate
        | Capability::WebFetch
        | Capability::WebSearch,
      ) => ToolOutcome::Failed("use an extension tool; discover tools with extension_tools".into()),
      Some(Capability::History) => {
        if !self.history_on.load(Ordering::Acquire) {
          return ToolOutcome::Failed("history search is disabled for this session".into());
        }
        let Some(slot) = self.slot.upgrade() else {
          return ToolOutcome::Failed("session is closed".into());
        };
        let self_id = slot.get_descriptor().id;
        let requested_session = call
          .arguments
          .get("session")
          .and_then(|value| value.as_str())
          .map(str::trim)
          .filter(|s| !s.is_empty());
        if let Some(target_raw) = requested_session {
          let Some(app) = slot.app.upgrade() else {
            return ToolOutcome::Failed("server is closed".into());
          };
          let expanded = match slot.aliases.expand(target_raw) {
            Ok(value) => value,
            Err(error) => return ToolOutcome::Failed(error.to_string()),
          };
          let target =
            match crate::application::peer_commands::resolve_session(&app, expanded).await {
              Ok(target) => target,
              Err(error) => return ToolOutcome::Failed(error.to_string()),
            };
          let target_id = target.get_descriptor().id;
          let cross_session = target_id != self_id;
          if cross_session && !slot.get_descriptor().tools.sessions {
            return ToolOutcome::Failed(
              "reading another session's history requires the Sessions capability to be enabled"
                .into(),
            );
          }
          self.history.execute_for(&target.reader, &target_id, cross_session, call, control).await
        } else {
          self.history.execute_for(&slot.reader, &self_id, false, call, control).await
        }
      }
      Some(Capability::Shell) => self.execute_shell(call, control).await,
      _ => ToolOutcome::Failed(format!("unknown tool: {}", call.name)),
    }
  }
}
