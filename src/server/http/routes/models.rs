use super::*;

pub(super) fn operator() -> Router<Arc<App>> {
  Router::new()
    .route("/provider-draft/models", post(providers::draft_models))
    .route("/providers/{id}/models", get(providers::models))
    .route("/providers/{id}/call", post(providers::call))
    .route("/providers/{id}/count-tokens", post(providers::count))
    .route("/providers/{id}/compact", post(providers::compact))
}
