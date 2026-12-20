//! HTTP adapters; domain operations live in the application layer.
use crate::application::app::App;
use crate::application::history_queries;
use crate::application::history_queries::{Around, HistoryQuery, Timeline};
use crate::server::error::ApiError;
use axum::{
  Json,
  extract::{Path, Query, State},
};
use serde_json::Value;
use std::sync::Arc;

// Optional display annotations; older servers can ignore this Accept parameter.
fn resource_status(headers: &axum::http::HeaderMap) -> bool {
  headers
    .get(axum::http::header::ACCEPT)
    .and_then(|v| v.to_str().ok())
    .is_some_and(|s| s.split(';').any(|p| p.trim() == "resources=status"))
}

pub async fn timeline(
  State(app): State<Arc<App>>,
  Path(id): Path<String>,
  Query(query): Query<Timeline>,
  headers: axum::http::HeaderMap,
) -> Result<Json<Value>, ApiError> {
  Ok(Json(history_queries::timeline(app, id, query, resource_status(&headers)).await?))
}
pub async fn replies(
  State(app): State<Arc<App>>,
  Path(id): Path<String>,
  Json(query): Json<history_queries::replies::Query>,
) -> Result<Json<Value>, ApiError> {
  Ok(Json(history_queries::replies::read(app, id, query).await?))
}
pub async fn query(
  State(app): State<Arc<App>>,
  Path(id): Path<String>,
  Json(query): Json<HistoryQuery>,
) -> Result<Json<Value>, ApiError> {
  Ok(Json(history_queries::query(app, id, query).await?))
}
pub async fn read(
  State(app): State<Arc<App>>,
  Path((id, sequence)): Path<(String, u64)>,
  Query(around): Query<Around>,
  headers: axum::http::HeaderMap,
) -> Result<Json<Value>, ApiError> {
  Ok(Json(history_queries::read(app, (id, sequence), around, resource_status(&headers)).await?))
}
