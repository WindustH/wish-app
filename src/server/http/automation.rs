use super::{App, Arc, Json, State, Value};
use crate::{application::automation, server::error::ApiError};
use axum::{extract::Path, http::HeaderMap};
pub(super) async fn manage(
  State(app): State<Arc<App>>,
  Path(id): Path<String>,
  Json(args): Json<Value>,
) -> Result<Json<Value>, ApiError> {
  Ok(Json(automation::operator(app, id, args).await?))
}
pub(super) async fn receive(
  State(app): State<Arc<App>>,
  Path(id): Path<String>,
  headers: HeaderMap,
  Json(input): Json<automation::External>,
) -> Result<Json<Value>, ApiError> {
  let token = super::bridge::bearer_token(&headers).ok_or_else(ApiError::unauthorized)?;
  Ok(Json(automation::receive(app, id, token.to_string(), input).await?))
}
