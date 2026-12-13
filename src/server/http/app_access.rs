//! Opt-in runtime grants. Never fall back to operator access for an application credential.
use super::App;
use crate::server::error::ApiError;
use axum::http::Method;
use serde::Deserialize;
use sha2::{Digest, Sha256};

#[derive(Clone, Copy, PartialEq, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Action {
  Input,
  Run,
  CurrentRun,
  Events,
  History,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Grant {
  name: String,
  sha256: String,
  session: uuid::Uuid,
  allow: Vec<Action>,
}

#[derive(Clone)]
pub(super) struct Caller(pub String);

pub(super) fn token(headers: &axum::http::HeaderMap) -> Option<&str> {
  super::api_contract::bearer_token(headers).filter(|s| s.starts_with("wish_app_"))
}

pub(super) async fn authorize(
  app: &App,
  path: &str,
  method: &Method,
  key: &str,
) -> Result<Caller, ApiError> {
  let deny = ApiError::unauthorized;
  if key.len() != 73 || !key[9..].bytes().all(|c| c.is_ascii_hexdigit()) {
    return Err(deny());
  }
  // Match exact canonical wire paths, not a prefix or an inferred route family.
  let (session, rest) =
    path.strip_prefix("/api/sessions/").and_then(|s| s.split_once('/')).ok_or_else(deny)?;
  let action = match (method, rest) {
    (&Method::POST, "input") => Action::Input,
    (&Method::POST, "run") => Action::Run,
    (&Method::GET, "runs/current") => Action::CurrentRun,
    (&Method::GET, "events") => Action::Events,
    (&Method::GET, "history") => Action::History,
    _ => return Err(deny()),
  };
  let digest = hex::encode(Sha256::digest(key.as_bytes()));
  let bytes = tokio::fs::read(&app.application_grants).await.map_err(|_| deny())?;
  let grants: Vec<Grant> = serde_json::from_slice(&bytes).map_err(|_| deny())?;
  let grant = grants
    .into_iter()
    .find(|g| {
      crate::utils::token::matches(&g.sha256, &digest)
        && g.session.to_string() == session
        && g.allow.contains(&action)
    })
    .ok_or_else(deny)?;
  Ok(Caller(grant.name))
}
