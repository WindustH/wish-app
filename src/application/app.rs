//! The application: what every handler reaches through its state - storage and the management
//! index, the configuration and what is built from it (providers, the shell, MCP servers, search
//! providers), the open sessions - and its lifecycle from startup to shutdown.
use super::accounts::{AccountRegistry, AccountRuntime};
use crate::application::{
  bridge::Bridge,
  browser_login::LoginManager,
  config::Config,
  config_file::ConfigFile,
  copilot_login::CopilotLoginManager,
  error::{ApplicationError, blocking},
  identity::read_secret,
  mcp::McpHub,
  provider::{self, Provider, Providers},
  search::SearchHub,
};
use crate::storage::data_dir::DataDir;
use crate::storage::management::ManagementStore;
use crate::{
  storage::{Storage, StorageOptions},
  task::ShellCommand,
};
use serde_json::Value;
use std::{
  path::PathBuf,
  sync::{Arc, RwLock},
};
use tokio::sync::Mutex as AsyncMutex;
mod lifecycle;
mod maintenance;
mod sessions;
mod settings;
use lifecycle::Lifecycle;

pub struct App {
  pub(super) storage: Storage,
  pub(super) projection_pending: std::sync::atomic::AtomicBool,
  pub(super) reclaim: Arc<tokio::sync::Notify>,
  pub(super) management: Arc<ManagementStore>,
  pub(super) config_file: AsyncMutex<ConfigFile>,
  pub browser_login: LoginManager,
  pub(super) copilot_login: CopilotLoginManager,
  /// Changes to the session list and the configuration, for `GET /events`.
  pub(super) events: tokio::sync::broadcast::Sender<Value>,
  pub(super) started: std::time::Instant,
  providers: RwLock<Providers>,
  pub(super) cooldowns: Arc<super::account_pool::CooldownTable>,
  /// The shell sessions without their own run commands under. A configuration save replaces it
  /// and hands the new one to those sessions (`SessionSlot::follow_global_shell`).
  pub(super) shell: RwLock<ShellCommand>,
  /// Serializes creation with first-input retries, including requests whose response was lost.
  pub(super) creation_lock: Arc<AsyncMutex<()>>,
  pub(super) drafts: Arc<AsyncMutex<super::draft_uploads::DraftInventory>>,
  pub(super) sessions: sessions::SessionCache,
  pub(super) data_dir: DataDir,
  pub bearer_token: Option<String>,
  pub(crate) application_grants: PathBuf,
  local_download_key: String,
  pub lifecycle: Lifecycle,
  pub(crate) previews: super::websites::Previews,
  /// How sessions' shells reach this server: `wish mcp` and `wish skill` go through it.
  pub bridge: Bridge,
  /// Wish's own skills: `skills` beside the configuration file.
  pub(super) skills_dir: PathBuf,
  /// MCP servers and their live connections.
  pub(super) mcp: McpHub,
  /// The search providers `web_search` asks.
  pub(super) search: SearchHub,
  pub(super) fetch: super::fetch::FetchHub,
  pub(super) images: super::image_generation::ImageHub,
  pub(super) sound: RwLock<(super::sound::SoundConfig, super::config::ProxyConfig)>,
  pub(super) accounts: RwLock<AccountRegistry>,
}

impl App {
  /// Existing token-authenticated read grants use the configured key. Even a tokenless
  /// server needs an unguessable short-lived read grant for media elements without headers.
  pub(crate) fn download_grant_key(&self) -> &str {
    self.bearer_token.as_deref().unwrap_or(&self.local_download_key)
  }

  pub async fn open(config: &Config, config_path: PathBuf) -> Result<Arc<Self>, ApplicationError> {
    let (canonical, migrated) = ConfigFile::normalize_stored(config)?;
    let config = &canonical;
    config.validate()?;
    let cooldowns = Arc::default();
    let pools = super::account_pool::ExtensionPools::new(Arc::clone(&cooldowns));
    let search = SearchHub::new(&config.resolved_search()?, &config.proxy, pools.clone())?;
    let shell = config.shell.resolve(&config.proxy)?;
    let data_dir = DataDir::new(config.data_dir.clone()).map_err(ApplicationError::internal)?;
    tokio::fs::create_dir_all(data_dir.root()).await.map_err(ApplicationError::internal)?;
    let (database, management_database) = (data_dir.database(), data_dir.management_database());
    let sample_limit = config.usage.stream_sample_limit;
    let (storage, management) = blocking(move || {
      let management = ManagementStore::open(&management_database)?;
      management.set_stream_sample_limit(sample_limit);
      // A limit lowered while the server was stopped applies now.
      if let Err(error) = management.merge_stream_samples() {
        eprintln!("merging stream samples failed: {error:?}");
      }
      Ok((Storage::open(database, StorageOptions::default())?, Arc::new(management)))
    })
    .await?;
    let lifecycle = Lifecycle::new();
    let providers =
      provider::build_all(config, Arc::clone(&cooldowns), &management, &lifecycle.tasks)?;
    let skills_dir = std::path::absolute(&config_path)
      .map_err(ApplicationError::internal)?
      .with_file_name("skills");
    // Made at once, so there is a place to put skills in.
    tokio::fs::create_dir_all(&skills_dir).await.map_err(ApplicationError::internal)?;
    let accounts = config.build_accounts()?;
    let mut config_file = ConfigFile::open(config_path, config.clone())?;
    if migrated {
      config_file.backup_before_migration().await?;
      config_file.write(config.clone()).await?;
    }
    let (events, _) = tokio::sync::broadcast::channel(256);
    let bearer_token = config.bearer_token_env.as_ref().map(|key| read_secret(key)).transpose()?;
    let mcp = McpHub::new(
      config.mcp.clone(),
      config.proxy.clone(),
      config.defaults.cwd.clone(),
      &providers,
    );
    let bridge = Bridge::new(&data_dir);
    let app = Arc::new(Self {
      cooldowns,
      reclaim: Default::default(),
      storage,
      projection_pending: Default::default(),
      management,
      config_file: AsyncMutex::new(config_file),
      browser_login: LoginManager::default(),
      copilot_login: CopilotLoginManager::default(),
      events,
      started: std::time::Instant::now(),
      providers: RwLock::new(providers),
      accounts: RwLock::new(accounts),
      shell: RwLock::new(shell),
      creation_lock: Arc::new(AsyncMutex::new(())),
      drafts: Arc::new(AsyncMutex::new(Default::default())),
      sessions: Default::default(),
      data_dir,
      bearer_token,
      local_download_key: format!(
        "{}{}",
        uuid::Uuid::new_v4().simple(),
        uuid::Uuid::new_v4().simple()
      ),
      previews: Default::default(),
      lifecycle,
      bridge,
      application_grants: skills_dir.with_file_name("applications.json"),
      skills_dir,
      mcp,
      search,
      fetch: super::fetch::FetchHub::new(
        config.fetch.clone(),
        config.proxy.clone(),
        pools.clone(),
      )?,
      sound: RwLock::new((config.sound.clone().unwrap_or_default(), config.proxy.clone())),
      images: super::image_generation::ImageHub::new(
        &config.image_generation,
        &config.proxy,
        pools.clone(),
      )?,
    });
    super::archives::recover(&app).await?;
    super::chat_run_projection::repair(&app).await?;
    crate::application::credentials::start_refresh_worker(&app);
    super::draft_uploads::start_reaper(&app);
    super::session_reclaim::start(&app);
    app.lifecycle.tasks.spawn(maintenance::run(app.clone()));
    Ok(app)
  }
  /// Resolve an account ID or a legacy model-service ID for sign-in and renewal.
  pub fn get_login_account(&self, id: &str) -> Result<Arc<AccountRuntime>, ApplicationError> {
    let account_id = if id.starts_with("account:") {
      id.to_owned()
    } else {
      let provider = self.get_provider(id)?;
      format!(
        "account:{}",
        provider
          .config
          .effective_credential_ids()
          .first()
          .ok_or_else(|| ApplicationError::invalid("provider has no account for sign-in"))?
      )
    };
    self.accounts.read().unwrap().get(&account_id).cloned().ok_or_else(ApplicationError::not_found)
  }
  pub fn get_service_accounts(&self) -> AccountRegistry {
    self.accounts.read().unwrap().clone()
  }
  pub fn get_provider(&self, id: &str) -> Result<Arc<Provider>, ApplicationError> {
    self
      .providers
      .read()
      .unwrap()
      .get(id)
      .filter(|p| p.config.enabled)
      .cloned()
      .ok_or_else(ApplicationError::not_found)
  }
  /// Every provider, enabled or not, as they stand now.
  pub fn get_providers(&self) -> Providers {
    self.providers.read().unwrap().clone()
  }
  pub async fn begin_shutdown(&self) {
    self.lifecycle.begin_shutdown();
    for slot in self.sessions.snapshot().await {
      slot.interrupt();
    }
  }
  pub async fn finish_shutdown(&self) -> Result<(), ApplicationError> {
    let slots: Vec<_> = self.sessions.snapshot().await;
    futures_util::future::join_all(slots.iter().map(|slot| slot.tools.browser.set_enabled(false)))
      .await;
    self.lifecycle.tasks.close();
    self.lifecycle.tasks.wait().await;
    self.mcp.close_all().await;
    // A supervisor can report an unknown task outcome even after stopping its other
    // processes. Still stop the other sessions and explicitly checkpoint/close storage.
    let mut shell_error = None;
    for slot in slots {
      if let Some(shell) = slot.tools.tasks()
        && let Err(error) = shell.shutdown().await
      {
        if shell_error.is_none() {
          shell_error = Some(ApplicationError::internal(error));
        } else {
          eprintln!("shutting down shell for {}: {error}", slot.get_descriptor().id);
        }
      }
    }
    let storage = self.storage.clone();
    let storage_result = blocking(move || {
      storage.shutdown()?;
      Ok(())
    })
    .await;
    if let Some(error) = shell_error {
      if let Err(storage_error) = storage_result {
        eprintln!("shutting down storage: {storage_error}");
      }
      return Err(error);
    }
    storage_result
  }
}
