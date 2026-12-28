//! Ordered Sound services share ChatGPT credentials, not model enablement or endpoints.
//! One service per account, one submission, no account fallback or retry.
use super::{
  accounts::{AccountConfig, AccountRegistry},
  config::Config,
  error::ApplicationError,
  session::SessionSlot,
};
use crate::{
  extensions::invocation::{Failure, Report, SoundRequest},
  tool::providers::{Catalog, Provider},
  utils::{atomic_file, bounded_file},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::Arc;

#[derive(Clone, Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct SoundConfig {
  pub order: Vec<String>,
  pub providers: BTreeMap<String, SoundService>,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct SoundService {
  pub credential_id: String,
  pub enabled: bool,
  pub proxy_enabled: bool,
}

impl SoundConfig {
  pub(super) fn from_models(config: &Config) -> Self {
    let mut services = Self::default();
    let mut models = config.providers.iter().collect::<Vec<_>>();
    models.sort_by_key(|(id, _)| *id != &config.defaults.provider);
    for (_, model) in models {
      if !model.enabled || model.preset.as_deref() != Some("openai_codex") {
        continue;
      }
      for id in model.effective_credential_ids() {
        let Some(account) = config.accounts.get(id).filter(|a| a.is_codex()) else { continue };
        if services.providers.contains_key(id) {
          continue;
        }
        // Retain the service ID used by existing commands and pending receipts.
        services.order.push(id.to_owned());
        services.providers.insert(
          id.to_owned(),
          SoundService {
            credential_id: id.to_owned(),
            enabled: true,
            proxy_enabled: account.proxy_enabled,
          },
        );
      }
    }
    services
  }

  pub(super) fn validate(
    &self,
    accounts: &BTreeMap<String, AccountConfig>,
  ) -> Result<(), ApplicationError> {
    let mut ids = BTreeSet::new();
    if self.providers.len() != self.order.len()
      || self
        .order
        .iter()
        .any(|id| id.trim().is_empty() || !self.providers.contains_key(id) || !ids.insert(id))
    {
      return Err(
        ApplicationError::invalid("invalid Sound service order").with_code("media.invalid_order"),
      );
    }
    let mut bound = BTreeSet::new();
    for service in self.providers.values() {
      let id = &service.credential_id;
      if !accounts.get(id).is_some_and(AccountConfig::is_codex) {
        return Err(
          ApplicationError::invalid("Sound requires a ChatGPT account")
            .with_code("media.account_incompatible"),
        );
      }
      if !bound.insert(id) {
        return Err(
          ApplicationError::invalid("duplicate Sound account").with_code("sound.account_duplicate"),
        );
      }
    }
    Ok(())
  }

  pub(super) fn catalog(&self, accounts: &AccountRegistry) -> Catalog {
    let mut providers = vec![];
    for (id, service) in &self.providers {
      let Some(a) = accounts.get(&format!("account:{}", service.credential_id)) else { continue };
      providers.push(Provider {
        id: id.clone(),
        name: a.config.name.clone(),
        preset: "openai_codex".into(),
        model: None,
        mask_editing: None,
        markup_editing: None,
        image_required: None,
        reference_images: None,
        image_options: None,
        enabled: service.enabled,
        available: a.enabled && a.config.is_codex() && !a.client.get_api_key().is_empty(),
      });
    }
    Catalog {
      default_order: self.order.clone(),
      providers,
      failure_policy: "one_account_no_resubmission",
    }
  }
}

pub(super) async fn run(
  owner: Arc<SessionSlot>,
  service: &str,
  request: SoundRequest,
) -> Result<Report, Failure> {
  let app = owner.app.upgrade().ok_or("server closed")?;
  let session = owner.get_descriptor().id;
  let (credential_id, account, proxy) = {
    let accounts = app.accounts.read().unwrap();
    let sound = app.sound.read().unwrap();
    let binding = sound
      .0
      .providers
      .get(service)
      .filter(|binding| binding.enabled)
      .ok_or("Sound service is no longer enabled")?;
    let credential_id = binding.credential_id.clone();
    let account = accounts
      .get(&format!("account:{credential_id}"))
      .filter(|a| a.enabled && a.config.is_codex() && !a.client.get_api_key().is_empty())
      .ok_or("ChatGPT account unavailable")?;
    (credential_id, account.clone(), sound.1.policy(binding.proxy_enabled))
  };
  let credentials = account.client.get_credentials();
  let root = app.data_dir.shell(&session).join("sound");
  let receipt = request.receipt().unwrap_or_else(uuid::Uuid::new_v4);
  let path = root.join(format!("{receipt}.json"));
  let mut saved = Value::Null;
  if request.receipt().is_some() {
    let bytes = bounded_file::read(&path, 4096)
      .await
      .map_err(|_| "Sound receipt not found in this session")?;
    saved = serde_json::from_slice(&bytes).map_err(|_| "invalid Sound receipt")?;
    // Pre-service receipts used the account key itself as the service ID.
    let original = saved["credential_id"].as_str().or_else(|| saved["service"].as_str());
    if saved["service"] != service
      || original != Some(credential_id.as_str())
      || saved["account"] != json!(credentials.account_id)
    {
      return Err("Check status with the original Sound account".into());
    }
  }
  let mut result = request.run(credentials, proxy, saved["task"].as_str()).await?;
  let _publication = owner.resource_publication.read().await;
  owner.require_live().map_err(|_| Failure::Unknown("session closed; do not resubmit".into()))?;
  let output = &mut result.output;
  output["provider"] = json!(service);
  let has_receipt = result.task.is_some() || request.receipt().is_some();
  if has_receipt || result.state.is_some() {
    tokio::fs::create_dir_all(&root)
      .await
      .map_err(|_| Failure::Unknown("Cannot store Sound receipt. Do not resubmit.".into()))?;
    if request.receipt().is_none()
      && let Some(task) = result.task
    {
      let record = json!({"task":task,"service":service,"credential_id":credential_id,"account":credentials.account_id});
      atomic_file::write(&path, record.to_string().as_bytes())
        .await
        .map_err(|_| Failure::Unknown("Cannot store Sound receipt. Do not resubmit.".into()))?;
    }

    if let Some(bytes) = result.state {
      output["continuation_saved"] =
        json!(atomic_file::write(&root.join(format!("{receipt}.dat")), &bytes).await.is_ok());
    }
  }
  if has_receipt && (output["status"] != "complete" || output["continuation_saved"] != true) {
    output["receipt"] = json!(receipt.to_string());
  }
  if let Some(wav) = result.wav {
    let resource =
      crate::storage::resources::save_upload(&app.management, &session, &owner.resource_dir, &wav)
        .await
        .map_err(|_| Failure::Unknown("Cannot save Sound audio. Do not resubmit.".into()))?;
    output["audio"] = json!(resource);
  }
  Ok(Report::json(result.output))
}
