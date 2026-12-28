//! Validate and stage live configuration updates separately from bootstrap.
use super::App;
use crate::application::{
  accounts::AccountRegistry,
  config::Config,
  error::ApplicationError,
  provider::{self, Providers},
  search::{PreparedSearch, SearchHub},
};
use crate::task::ShellCommand;
use serde_json::{Value, json};
use std::sync::{Arc, RwLock};

/// A configuration, checked and built, waiting for its file to be written.
struct PreparedConfig {
  accounts: AccountRegistry,
  providers: Providers,
  search: PreparedSearch,
  fetch: crate::application::fetch::PreparedFetch,
  images: crate::application::image_generation::PreparedImages,
  shell: ShellCommand,
}

impl App {
  /// Saves the configuration a settings page sends, named at the revision it read, and puts it in
  /// place. Nothing is written or changed unless all of it checks out.
  pub async fn save_config(
    &self,
    revision: String,
    value: Value,
  ) -> Result<Value, ApplicationError> {
    let mut file = self.config_file.lock().await;
    let next = file.read_save(&revision, value).await?;
    next
      .defaults
      .tools
      .script_permissions
      .validate_new(
        &file.config.defaults.tools.script_permissions,
        self.data_dir.root(),
        &file.path,
      )
      .await?;
    let prepared = self.prepare_config(&next, &file.config)?;
    file.write(next).await?;
    self.apply_config(prepared, &file.config).await;
    let _ = self.events.send(json!({"type":"configuration_changed"}));
    file.redacted()
  }

  /// A renewal changes account material, not service topology. Reuse transports, caches
  /// and shared credential cells; only authenticated MCP endpoints may need reconnecting.
  pub(in crate::application) async fn save_renewed_credentials(
    &self,
    revision: String,
    next: Config,
    id: &str,
    credentials: &crate::protocol::endpoint::Credentials,
  ) -> Result<(), ApplicationError> {
    self.lifecycle.require_open()?;
    let mut file = self.config_file.lock().await;
    file.check_revision(&revision).await?;
    let config = next.accounts.get(id).ok_or_else(ApplicationError::not_found)?;
    let account_key = format!("account:{id}");
    let mut account = self
      .accounts
      .read()
      .unwrap()
      .get(&account_key)
      .map(|account| account.as_ref().clone())
      .ok_or_else(ApplicationError::not_found)?;
    let mut renewed = account.client.get_credentials().clone();
    renewed.api_key = credentials.api_key.clone();
    renewed.refresh_token = config.refresh_token.clone();
    renewed.expires_at = config.expires_at;
    if credentials.account_id.is_some() {
      renewed.account_id = credentials.account_id.clone();
    }
    if credentials.project.is_some() {
      renewed.project = credentials.project.clone();
    }
    account.config = config.clone();
    account.client = account.client.with_credentials(renewed.clone());
    let mut providers = self.providers.read().unwrap().clone();
    for provider in providers.values_mut().filter(|provider| provider.config.uses_account(id)) {
      let provider = Arc::make_mut(provider);
      provider.renew_account(id, config, &renewed);
    }
    // Search adapters with an embedded account key are the only service definitions
    // that need rebuilding; media/fetch runners receive the account registry per call.
    let search = next
      .search
      .providers
      .values()
      .any(|provider| provider.credential_id.as_deref() == Some(id))
      .then(|| SearchHub::prepare(&next.resolved_search()?, &next.proxy))
      .transpose()?;
    file.write(next).await?;
    for provider in providers.values().filter(|provider| provider.config.uses_account(id)) {
      if let Some(slot) = provider.accounts.iter().find(|s| s.account_id == id) {
        *slot.credentials.write().unwrap() = renewed.clone();
      }
    }
    *account.current.write().unwrap() = false;
    account.current = Arc::new(RwLock::new(true));
    self.cooldowns.clear_global(id);
    self.accounts.write().unwrap().insert(account_key, Arc::new(account));
    if let Some(search) = search {
      self.search.apply(search);
    }
    self.mcp.apply(
      file.config.mcp.clone(),
      file.config.proxy.clone(),
      file.config.defaults.cwd.clone(),
      &providers,
    );
    *self.providers.write().unwrap() = providers;
    let _ = self.events.send(json!({"type":"configuration_changed"}));
    Ok(())
  }
  /// Checks a configuration a save sends against the current one, and builds what it describes.
  fn prepare_config(
    &self,
    next: &Config,
    current: &Config,
  ) -> Result<PreparedConfig, ApplicationError> {
    next.validate()?;
    let search = SearchHub::prepare(&next.resolved_search()?, &next.proxy)?;
    let fetch = crate::application::fetch::FetchHub::prepare(&next.fetch, &next.proxy)?;
    let images =
      crate::application::image_generation::ImageHub::prepare(&next.image_generation, &next.proxy)?;
    let shell = next.shell.resolve(&next.proxy)?;
    if next.listen != current.listen
      || next.ssh != current.ssh
      || next.data_dir != current.data_dir
      || next.bearer_token_env != current.bearer_token_env
      || next.web_dir != current.web_dir
      || next.allowed_hosts != current.allowed_hosts
    {
      return Err(ApplicationError::invalid(
        "listen, ssh, data_dir, bearer_token_env, web_dir and allowed_hosts are startup settings; edit \
         the file and restart",
      ).with_code("config.restart_required"));
    }
    let providers =
      provider::build_all(next, self.cooldowns.clone(), &self.management, &self.lifecycle.tasks)?;
    if !next.defaults.provider.is_empty() && !providers.contains_key(&next.defaults.provider) {
      return Err(ApplicationError::config_field(
        "defaults.provider",
        "not_found",
        "default provider does not exist",
      ));
    }
    if !next.defaults.cwd.is_absolute() && !crate::application::workspace::auto(&next.defaults.cwd)
    {
      return Err(ApplicationError::config_field(
        "defaults.cwd",
        "absolute_path",
        "default cwd must be auto or an absolute path",
      ));
    }
    // Check exactly the same engine constraints as creation without opening
    // a throwaway SQLite database and starting a storage worker on every save.
    next.defaults.session_config().validate()?;
    let accounts = next.build_accounts()?;
    Ok(PreparedConfig { accounts, providers, search, fetch, images, shell })
  }
  async fn apply_config(&self, prepared: PreparedConfig, config: &Config) {
    let PreparedConfig { accounts, mut providers, search, fetch, images, shell } = prepared;
    {
      let previous = self.providers.read().unwrap();
      for (id, provider) in &mut providers {
        if let Some(old) = previous.get(id) {
          Arc::make_mut(provider).inherit_credentials(old);
        }
      }
    }
    self.mcp.apply(
      config.mcp.clone(),
      config.proxy.clone(),
      config.defaults.cwd.clone(),
      &providers,
    );
    self.search.apply(search);
    self.fetch.apply(fetch);
    self.images.apply(images);
    self.management.set_stream_sample_limit(config.usage.stream_sample_limit);
    let management = self.management.clone();
    self.lifecycle.while_open(|| {
      self.lifecycle.tasks.spawn(async move {
        let result = crate::utils::blocking::io(move || management.merge_stream_samples()).await;
        if !matches!(result, Ok(Ok(_))) {
          eprintln!("merging stream samples failed: {result:?}");
        }
      })
    });
    {
      let mut registry = self.accounts.write().unwrap();
      for (key, old) in registry.iter() {
        *old.current.write().unwrap() = false;
        if accounts
          .get(key)
          .is_none_or(|new| new.client.get_credentials() != old.client.get_credentials())
          && let Some(id) = key.strip_prefix("account:")
        {
          self.cooldowns.clear_global(id);
        }
      }
      // Publish bindings and proxy together while excluding credential readers.
      *self.sound.write().unwrap() =
        (config.sound.clone().unwrap_or_default(), config.proxy.clone());
      *registry = accounts;
    }
    *self.providers.write().unwrap() = providers;
    *self.shell.write().unwrap() = shell.clone();
    for slot in self.sessions.snapshot().await {
      slot.follow_global_shell(&shell, &config.proxy);
    }
  }
}
