//! The built-in tools of a session: which optional ones it has (its switches), the executor that
//! runs them, and the shell its commands run under.
mod extensions;
use super::{SessionSlot, ToolChanges, ToolSwitches};
use crate::application::{
  config::{ProxyConfig, ShellSettings},
  error::{ApplicationError, blocking},
};
use crate::capability::Capability;
use crate::storage::blobs;
use crate::{
  executor::{ExecutionControl, tool::ToolExecutor},
  protocol::ContentBlock,
  session::{Session, SessionConfig, ToolCall, ToolOutcome},
  task::{ShellCommand, TaskConfig},
  tool::{
    ask_user::AskUserTool,
    history::HistoryTools,
    perceive,
    shell::ShellTool,
    web_search::{SearchBackend, SearchService},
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
pub(crate) type BlobPublication = Arc<tokio::sync::OwnedRwLockReadGuard<()>>;
pub(crate) struct PublishedOutcome {
  pub outcome: ToolOutcome,
  pub publication: Option<BlobPublication>,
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
  image_generate: crate::tool::image_generate::ImageService,
  pub web_fetch: crate::application::fetch::reader::PageReader,
  pub web_search: SearchService,
  pub history: HistoryTools,
  history_on: AtomicBool,
  slot: Weak<SessionSlot>,
  publications: Mutex<HashMap<String, BlobPublication>>,
}
impl SessionTools {
  pub(crate) fn resolve_command(&self, call: &mut ToolCall) -> Result<(), String> {
    if let Some(c) = Capability::from_command(&call.name)
      && matches!(c, Capability::WebSearch | Capability::WebFetch | Capability::ImageGenerate)
      && crate::extensions::catalog::find(&call.name).is_none()
    {
      let listing = provider_listing(self.slot.clone(), c)()?;
      crate::application::shortcuts::resolve(call, c, listing)?;
    }
    Ok(())
  }
  pub(crate) fn specifications(&self, capability: Capability) -> Vec<crate::protocol::Tool> {
    match capability {
      Capability::Event => vec![crate::application::automation::specification()],
      Capability::Script => vec![crate::application::script::specification()],
      Capability::History => self.history.get_specifications(),
      Capability::Perceive => vec![perceive::specification()],
      Capability::Blob => vec![crate::application::blob_access::specification()],
      Capability::Sessions => vec![crate::application::session_access::specification()],
      Capability::Task => vec![crate::application::task_access::specification()],
      Capability::Shell => {
        self.shell_on.load(Ordering::Acquire).then(ShellTool::specifications).unwrap_or_default()
      }
      Capability::Browser => vec![crate::application::browser::specification()],
      Capability::AskUser => vec![self.ask_user.get_specification()],
      Capability::ExtensionDiscovery => vec![extensions::specification()],
      Capability::WebFetch | Capability::WebSearch | Capability::ImageGenerate => Vec::new(),
    }
  }

  pub fn new(
    slot: Weak<SessionSlot>,
    shell_config: TaskConfig,
    session: &Session,
    session_id: &str,
  ) -> Self {
    let web_fetch =
      make_fetch(slot.clone(), session_id, shell_config.capture_dir.join("web-fetch"));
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
      image_generate: make_image_generate(slot.clone()),
      web_fetch,
      web_search: SearchService::new(search_backend(slot.clone()), session_id.to_owned()),
      history: HistoryTools::new(session),
      history_on: AtomicBool::new(true),
      slot,
      publications: Mutex::new(HashMap::new()),
    }
  }
  pub(crate) async fn execute_published(
    &self,
    call: &ToolCall,
    control: &ExecutionControl,
  ) -> PublishedOutcome {
    if call.name == "script" {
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
      let guard = slot.blob_publication.clone().read_owned().await;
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
    self.browser.set_enabled(switches.browser).await;
    self.history_on.store(switches.history_search, Ordering::Release);
    self.shell_on.store(switches.shell, Ordering::Release);
    self.ask_user_on.store(switches.ask_user, Ordering::Release);
    self.web_search_on.store(switches.web_search, Ordering::Release);
    self.web_fetch_on.store(switches.web_fetch, Ordering::Release);
    self.image_generate_on.store(switches.image_generate, Ordering::Release);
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
        crate::application::background_tools::finish_shell(&slot, &id, command, result, edits).await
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
    });
  }
  async fn perceive(
    &self,
    call: &ToolCall,
    control: &ExecutionControl,
    publication: Option<BlobPublication>,
  ) -> ToolOutcome {
    let mut call = call.clone();
    if let Some(slot) = self.slot.upgrade()
      && slot.get_descriptor().tools.shell
      && let Some(path) = call.arguments["path"].as_str()
    {
      match slot.aliases.expand(path) {
        Ok(path) => {
          let id = std::path::Path::new(&path)
            .strip_prefix(&slot.blob_dir)
            .ok()
            .and_then(|p| p.to_str())
            .filter(|id| blobs::is_blob_id(id));
          if let Some(id) = id {
            let owner = slot.get_descriptor().id;
            match blobs::read_description(&slot.management, &owner, &slot.blob_dir, id).await {
              Ok(blob) if !blob.path.is_empty() => call.arguments["path"] = json!(blob.path),
              _ => call.arguments["path"] = json!(path),
            }
          } else {
            call.arguments["path"] = json!(path);
          }
        }
        Err(error) => return ToolOutcome::Failed(error.to_string()),
      }
    }
    let Some(slot) = self.slot.upgrade() else {
      return ToolOutcome::Failed("the session is closed".into());
    };
    let work = async {
      let mut sel = perceive::Selection::parse(&call)?;
      let original_path = sel.path.clone();
      let _snapshot;
      if !slot.get_descriptor().tools.shell {
        _snapshot =
          crate::application::script::snapshot(slot.clone(), &sel.path.to_string_lossy()).await?;
        sel.path = _snapshot.path().to_owned();
      }
      let header = crate::application::model_media::signature(&sel.path).await?;
      if crate::utils::image_format::supported_mime(&header).is_some()
        || crate::utils::image_format::unsupported_format(&header) != "unknown or corrupt data"
      {
        // A still image (or the first animation frame) has no selectable pages or clip.
        // Provider-filled selectors must not prevent or change its normal decoding.
        let image = crate::utils::model_image::prepare_file(&sel.path).await?;
        let original = tokio::fs::metadata(&sel.path).await.map_err(|e| e.to_string())?.len();
        let output = json!({"kind":"image","path":original_path,"mime_type":image.mime,"byte_count":image.bytes.len(),"original_byte_count":original,"model_image_max_edge":2048});
        return Ok(Self::store_image(slot, publication, image, output).await);
      }
      let app = slot.app.upgrade().ok_or("server is closed")?;
      let desc = slot.get_descriptor();
      let provider = app.get_provider(&desc.provider).map_err(|e| e.to_string())?;
      let model = slot.status.lock().unwrap().config.model.clone();
      let policy = crate::application::model_media::Policy::new(&provider, &model);
      let prepared = crate::application::model_media::prepare(&sel, &policy).await?;
      let (block, mut output) =
        prepared.store(&slot.management, &desc.id, &slot.blob_dir, &policy).await?;
      output["path"] = json!(original_path);
      drop(publication);
      Ok::<_, String>(ToolOutcome::SuccessWithInput {
        output,
        input: vec![block],
        model_text: Some(
          "Prepared native input; check the following content for delivery or omission.".into(),
        ),
      })
    };
    match control.run_until_cancelled(Box::pin(work)).await {
      Some(Ok(outcome)) => outcome,
      Some(Err(e)) => ToolOutcome::Failed(format!("perceive: {e}")),
      None => ToolOutcome::Cancelled,
    }
  }
  async fn store_image(
    slot: Arc<SessionSlot>,
    publication: Option<BlobPublication>,
    image: Arc<crate::utils::model_image::Prepared>,
    mut output: serde_json::Value,
  ) -> ToolOutcome {
    let owner_id = slot.get_descriptor().id;
    let saved = blocking(move || {
      let _publication = publication;
      let path = blobs::save_input_bytes(&slot.management, &owner_id, &slot.blob_dir, &image.bytes)
        .map_err(ApplicationError::internal)?;
      let blob_id = path.file_name().unwrap().to_string_lossy().into_owned();
      slot.aliases.blob(&blob_id)?;
      Ok((
        path,
        ContentBlock::ImageRef {
          mime_type: image.mime.into(),
          blob_id,
          byte_count: image.bytes.len(),
          dimensions: Some(image.output_dimensions),
        },
      ))
    })
    .await;
    match saved {
      Ok((path, block)) => {
        output["session_path"] = json!(path);
        ToolOutcome::SuccessWithInput {
          output,
          input: vec![block],
          model_text: Some(String::new()),
        }
      }
      Err(error) => ToolOutcome::Failed(error.to_string()),
    }
  }
}
/// Searches with the application's search providers as they stand at the moment of the search.
fn search_backend(slot: Weak<SessionSlot>) -> SearchBackend {
  Arc::new(move |query, provider| {
    let owner = slot.upgrade();
    let app = owner.as_ref().and_then(|slot| slot.app.upgrade());
    let observer = owner.map(|slot| slot.retry_observer());
    Box::pin(async move {
      let app = app.ok_or_else(|| vec!["the server is shutting down".to_owned()])?;
      let found = app
        .search
        .search(&app.get_service_accounts(), &query, observer, provider.as_deref())
        .await?;
      Ok(found)
    })
  })
}
/// Publishes the session's open questions whenever they change: its index record and a change
/// notice.
fn questions_changed(slot: Weak<SessionSlot>) -> impl Fn() + Send + Sync + 'static {
  move || {
    let Some(slot) = slot.upgrade() else { return };
    let tasks = slot.tasks.clone();
    tasks.spawn(async move {
      if let Err(error) = blocking(move || slot.persist_index()).await {
        eprintln!("persisting question status failed: {error}");
      }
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
    let Some(input) = input else {
      return self.retain_publication(call, self.execute_published(call, control).await);
    };
    if matches!(call.name.as_str(), "shell" | "shell_edit") {
      if !self.shell_on.load(Ordering::Acquire) {
        return ToolOutcome::Failed("shell is not enabled for this session".into());
      }
      let shell = match self.task_manager().await {
        Ok(tasks) => ShellTool::from_tasks(tasks.clone()),
        Err(error) => return ToolOutcome::Failed(error.to_string()),
      };
      let epoch = self.slot.upgrade().map(|slot| slot.get_schedule_epoch());
      let outcome = shell.execute_with_input(call, control, Some(input)).await;
      if let ToolOutcome::Report { output, .. } = &outcome {
        self.notify_background(output, call.arguments["command"].clone(), epoch).await;
      }
      return if let Some(slot) = self.slot.upgrade() {
        crate::application::env_aliases::shorten_outcome(&slot.aliases, &slot.management, outcome)
          .await
      } else {
        outcome
      };
    }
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
      Some(Arc::new(slot.blob_publication.clone().read_owned().await))
    } else {
      None
    };
    self.execute_inner(call, control, publication).await
  }
  async fn execute_inner(
    &self,
    call: &ToolCall,
    control: &ExecutionControl,
    publication: Option<BlobPublication>,
  ) -> ToolOutcome {
    if crate::extensions::catalog::is_tool(&call.name) {
      return self.execute_extension(call, control).await;
    }
    match Capability::from_tool(&call.name) {
      Some(Capability::Event) => {
        let Some(slot) = self.slot.upgrade() else { return ToolOutcome::Cancelled };
        crate::application::automation::tool(slot, call).await
      }
      Some(Capability::Perceive) => self.perceive(call, control, publication).await,
      Some(Capability::Blob) => {
        let Some(slot) = self.slot.upgrade() else {
          return ToolOutcome::Failed("session is closed".into());
        };
        let Some(app) = slot.app.upgrade() else {
          return ToolOutcome::Failed("server is closed".into());
        };
        let request = match crate::application::blob_access::parse_request(&call.arguments) {
          Ok(request) => request,
          Err(error) => return ToolOutcome::Failed(error.to_string()),
        };
        match control
          .run_until_cancelled(Box::pin(crate::application::blob_access::execute(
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
      Some(Capability::AskUser) => {
        if !self.ask_user_on.load(Ordering::Acquire) {
          return ToolOutcome::Failed("ask_user is not enabled for this session".into());
        }
        self.ask_user.execute(call, control).await
      }
      Some(Capability::ImageGenerate | Capability::WebFetch | Capability::WebSearch) => {
        ToolOutcome::Failed("use an extension tool; discover tools with extension_tools".into())
      }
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
        config.tools.extend(self.tools.specifications(capability));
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

fn make_fetch(
  slot: Weak<SessionSlot>,
  session_id: &str,
  directory: std::path::PathBuf,
) -> crate::application::fetch::reader::PageReader {
  let conversation = session_id.to_owned();
  crate::application::fetch::reader::PageReader::new(
    Arc::new(move |url, refresh, provider| {
      let owner = slot.upgrade();
      let app = owner.as_ref().and_then(|s| s.app.upgrade());
      let observer = owner.map(|s| s.retry_observer());
      let conversation = conversation.clone();
      Box::pin(async move {
        let app = app.ok_or("server is shutting down")?;
        let accounts = app.get_service_accounts();
        app
          .fetch
          .fetch(&url, refresh, &conversation, &accounts, observer, provider.as_deref())
          .await
      })
    }),
    directory,
  )
}

fn make_image_generate(slot: Weak<SessionSlot>) -> crate::tool::image_generate::ImageService {
  let providers = provider_listing(slot.clone(), Capability::ImageGenerate);
  crate::tool::image_generate::ImageService(
    Arc::new(move |request| {
      let owner = slot.upgrade();
      Box::pin(async move {
        let owner = owner.ok_or("session is closed")?;
        let app = owner.app.upgrade().ok_or("server is shutting down")?;
        let owner_id = owner.get_descriptor().id;
        app
          .images
          .generate(
            &request,
            &app.get_service_accounts(),
            &app.management,
            &owner_id,
            &owner.blob_dir,
          )
          .await
      })
    }),
    providers,
  )
}

/// Read current service state on each discovery call; never embed credentials or
/// mutable provider lists in cached model tool definitions.
fn provider_listing(
  slot: Weak<SessionSlot>,
  capability: Capability,
) -> crate::tool::providers::Listing {
  Arc::new(move || {
    let owner = slot.upgrade().ok_or("session is closed")?;
    let app = owner.app.upgrade().ok_or("server is shutting down")?;
    let accounts = app.get_service_accounts();
    match capability {
      Capability::WebSearch => Ok(app.search.provider_catalog(&accounts)),
      Capability::WebFetch => Ok(app.fetch.provider_catalog(&accounts)),
      Capability::ImageGenerate => Ok(app.images.provider_catalog(&accounts)),
      _ => Err("tool does not support provider discovery".into()),
    }
  })
}
