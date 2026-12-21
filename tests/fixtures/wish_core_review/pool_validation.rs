// A local context probe must be usable even when no generation can start.
pub(super) async fn review_validation(root: std::path::PathBuf) {
  use super::{config::Config, provider::Provider, session_model::SessionModel};
  use crate::{executor::model::ModelCaller, protocol::Request};
  use serde_json::json;

  let config: Config = serde_json::from_value(json!({
    "accounts": {"a": {}, "b": {}},
    "providers": {"p": {"credential_ids": ["a", "b"], "auth": "none",
      "protocol": "openai_chat", "base_url": "http://127.0.0.1:1", "path": "/unused"}}
  }))
  .unwrap();
  let cooldowns = Arc::new(CooldownTable::default());
  let provider =
    Provider::configured("p", &config.providers["p"], &config, cooldowns.clone()).unwrap();
  cooldowns.mark("a", &Scope::Model("model".into()), AccountFailure::RateLimited, None);
  cooldowns.mark("b", &Scope::Catalog, AccountFailure::AuthFailed, None);
  let db = crate::storage::management::ManagementStore::open(&root.join("management.sqlite")).unwrap();
  let model = SessionModel::new(Arc::new(provider), Arc::new(db), "fixture".into(), root, Clone::clone);
  for block in [
    json!({"Text": {"text": "probe"}}),
    json!({"ImageRef": {
      "resource_id": "a".repeat(64), "byte_count": 4, "mime_type": "image/png"
    }}),
  ] {
    let request: Request =
      serde_json::from_value(json!({"model": "model", "stream": false, "tools": [],
      "conversation": [{"User": {"content": [block]}}]}))
      .unwrap();
    model.validate_request(&request).await.expect("local render must not require a ready account");
    assert!(matches!(model.call(&request).await,
      Err(Error::PoolCoolingDown { .. })));
  }
}
