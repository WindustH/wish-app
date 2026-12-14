//! Opt-in runtime grants. Never fall back to operator access for an application credential.
use super::{App, Request, Response};
use crate::application::runtime_access::{ApplicationInput, Submission};
use crate::server::error::ApiError;
use axum::http::Method;
use axum::{Json, extract::FromRequest, response::IntoResponse};
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::sync::Arc;

#[derive(Clone, Copy, PartialEq, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Action {
  Input,
  Steer,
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

pub(super) use crate::application::runtime_access::Caller;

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
  let mut matches = grants.into_iter().filter(|g| {
    crate::utils::token::matches(&g.sha256, &digest)
      && g.session.to_string() == session
      && g.allow.contains(&action)
  });
  let grant = matches.next().ok_or_else(deny)?;
  if matches.next().is_some() || grant.name.trim().is_empty() || grant.name.len() > 256 {
    return Err(deny());
  }
  let steer = grant.allow.contains(&Action::Input) && grant.allow.contains(&Action::Steer);
  Ok(Caller::new(grant.name, grant.session, key, steer))
}

/// Select the input schema before JSON decoding. A malformed application body
/// must never fall back to the operator's wider permissions or steer default.
pub(super) struct InputBody(pub Submission);
impl FromRequest<Arc<App>> for InputBody {
  type Rejection = Response;
  async fn from_request(mut req: Request, app: &Arc<App>) -> Result<Self, Self::Rejection> {
    if let Some(caller) = req.extensions_mut().remove::<Caller>() {
      let Json(body) = Json::<ApplicationInput>::from_request(req, app).await.map_err(|_| {
        ApiError::invalid(
          "application input requires text, UUID request_id, optional mode and metadata only",
        )
        .into_response()
      })?;
      Ok(Self(Submission::Application(caller, body)))
    } else {
      let Json(input) = Json::from_request(req, app).await.map_err(IntoResponse::into_response)?;
      Ok(Self(Submission::Operator(input)))
    }
  }
}
