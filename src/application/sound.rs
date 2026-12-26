//! Sound is attached to enabled Codex model accounts. No parallel credentials, provider
//! fallback, or integration with user-supplied MCP endpoints. Only audio is published.
use super::{app::App, session::SessionSlot};
use crate::{
  extensions::invocation::{Failure, Report, SoundRequest},
  tool::providers::{Catalog, Provider},
  utils::{atomic_file, bounded_file},
};
use serde_json::{Value, json};
use std::sync::Arc;

pub(super) fn catalog(app: &App, current: &str) -> Catalog {
  let accounts = app.get_service_accounts();
  let mut models = app.get_providers().into_iter().collect::<Vec<_>>();
  models.sort_by_key(|(id, _)| id != current);
  let mut providers: Vec<Provider> = vec![];
  for (_, model) in models {
    if !model.config.enabled || model.config.preset.as_deref() != Some("openai_codex") {
      continue;
    }
    for id in model.config.effective_credential_ids() {
      let Some(a) = accounts.get(&format!("account:{id}")) else { continue };
      if !a.enabled || !a.config.is_codex() || providers.iter().any(|p| p.id == id) {
        continue;
      }
      providers.push(Provider {
        id: id.into(),
        name: a.config.name.clone(),
        preset: "openai_codex".into(),
        model: None,
        mask_editing: None,
        markup_editing: None,
        image_required: None,
        reference_images: None,
        image_options: None,
        enabled: true,
        available: !a.client.get_api_key().is_empty(),
      });
    }
  }
  Catalog {
    default_order: providers.iter().map(|p| p.id.clone()).collect(),
    providers,
    failure_policy: "one_account_no_resubmission",
  }
}

pub(super) async fn run(
  owner: Arc<SessionSlot>,
  service: &str,
  request: SoundRequest,
) -> Result<Report, Failure> {
  let app = owner.app.upgrade().ok_or("server closed")?;
  let session = owner.get_descriptor().id;
  let config = app.config_file.lock().await;
  if !config
    .config
    .providers
    .values()
    .any(|p| p.enabled && p.preset.as_deref() == Some("openai_codex") && p.uses_account(service))
  {
    return Err("The Codex model account is no longer enabled".into());
  }
  let account = app
    .get_service_accounts()
    .get(&format!("account:{service}"))
    .filter(|a| a.enabled && a.config.is_codex() && !a.client.get_api_key().is_empty())
    .cloned()
    .ok_or("ChatGPT account unavailable")?;
  let credentials = account.client.get_credentials();
  let proxy = config.config.proxy.policy(account.config.proxy_enabled);
  drop(config);
  let root = app.data_dir.shell(&session).join("sound");
  let receipt = request.receipt().unwrap_or_else(uuid::Uuid::new_v4);
  let path = root.join(format!("{receipt}.json"));
  let mut saved = Value::Null;
  if request.receipt().is_some() {
    let bytes = bounded_file::read(&path, 4096)
      .await
      .map_err(|_| "Sound receipt not found in this session")?;
    saved = serde_json::from_slice(&bytes).map_err(|_| "invalid Sound receipt")?;
    if saved["service"] != service || saved["account"] != json!(credentials.account_id) {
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
      let record = json!({"task":task,"service":service,"account":credentials.account_id});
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
