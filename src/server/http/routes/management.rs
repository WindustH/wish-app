use super::*;

pub(super) fn operator() -> Router<Arc<App>> {
  Router::new()
    .route("/sessions/{id}/delete-preview", get(manage::delete_preview))
    .route("/sessions/{id}/export", post(archives::export))
    .route("/exports/{id}", get(archives::download_export))
    .route("/archives", get(archives::list))
    .route("/archives/{id}", get(archives::detail).delete(archives::remove))
    .route("/archives/{id}/download-grant", post(archives::download_grant))
    .route("/archives/{id}/download", get(archives::download))
    .route("/archives/{id}/restore-preview", get(archives::restore_preview))
    .route(
      "/archives/{id}/restore",
      post(archives::restore).layer(axum::extract::DefaultBodyLimit::max(8192)),
    )
    .route("/archive-restores/{id}", get(archives::restore_status))
    .route("/status", get(status::status))
    .route("/storage", get(storage::storage))
    .route("/storage/sessions", get(storage::session_storage))
    .route("/storage/sessions/{id}/preview", get(storage::session_preview))
    .route("/storage/prune", post(storage::prune))
    .route("/storage/detail", get(storage::detail))
    .route("/storage/prune-usage", post(storage::prune_usage))
    .route("/usage", get(usage::global_usage))
    .route("/usage/sessions", get(usage::sessions))
    .route("/usage/accounts", get(usage::accounts))
    .route("/usage/series", get(usage::global_series))
    .route("/usage/daily", get(usage::global_daily))
    .route("/sessions/{id}/usage", get(usage::session_usage))
    .route("/sessions/{id}/usage/series", get(usage::session_series))
    .route("/sessions/{id}/usage/daily", get(usage::session_daily))
    .route("/config", get(config::get).put(config::save))
    .route("/proxy-environment", get(config::proxy_environment))
    .route("/defaults", get(config::defaults))
    .route("/provider-presets", get(|| async { Json(presets::provider_presets()) }))
    .route("/search-presets", get(|| async { Json(presets::search_presets()) }))
    .route(
      "/image-presets",
      get(|| async {
        Json(serde_json::json!({"presets": crate::application::image_generation::presets()}))
      }),
    )
    .route("/fetch-presets", get(|| async { Json(crate::application::fetch::presets()) }))
    .route("/providers", get(providers::list))
    .route("/providers/{id}", get(providers::get))
    .route("/providers/{id}/account", get(providers::account))
    .route(
      "/providers/{id}/chatgpt-login",
      post(browser_login::start_chatgpt).get(browser_login::status_chatgpt),
    )
    .route("/providers/{id}/chatgpt-login/complete", post(browser_login::complete_chatgpt))
    .route(
      "/providers/{id}/google-login",
      post(browser_login::start_google).get(browser_login::status_google),
    )
    .route("/providers/{id}/google-login/complete", post(browser_login::complete_google))
    .route("/providers/{id}/copilot-login", post(copilot_login::start).get(copilot_login::status))
    .route("/sessions/batch-delete", post(manage::batch_delete_sessions))
    .route("/conversations", get(sessions::conversations))
    .route("/conversations/move", post(folders::move_entries))
    .route("/conversations/pin", post(folders::pin))
    .route("/folders", get(folders::list).post(folders::create))
    .route("/folders/{id}/preview", get(folders::preview))
    .route("/folders/{id}/archive", post(folders::archive))
    .route("/folders/{id}", patch(folders::rename).delete(folders::delete))
    .route("/sessions/{id}/completion-seen", post(sessions::completion_seen))
    .route("/sessions/{id}/config", put(sessions::set_config))
    .route("/sessions/{id}/metadata", put(sessions::set_metadata))
    .route("/sessions/{id}/tools", put(sessions::set_tools))
}

pub(super) fn mixed() -> Router<Arc<App>> {
  Router::new()
    .route("/sessions/{id}/parent", post(manage::set_parent))
    .route("/sessions/{id}/archive", post(archives::archive))
}
