//! The operator transport is versioned independently of the executable and on-disk format.
//! Pair by request header, never by URL.
use super::{App, Request, Response, State, media_grant};
use crate::server::error::ApiError;
use axum::{http::HeaderMap, middleware::Next, response::IntoResponse};
use serde_json::json;
use std::sync::Arc;

pub(super) const VERSION: u32 = 5;
const HEADER: &str = "x-wish-api-contract";

pub(super) fn require(headers: &HeaderMap) -> Result<(), ApiError> {
  static EXPECTED: std::sync::LazyLock<String> = std::sync::LazyLock::new(|| VERSION.to_string());
  let mut values = headers.get_all(HEADER).iter();
  if values.next().and_then(|v| v.to_str().ok()) == Some(EXPECTED.as_str())
    && values.next().is_none()
  {
    Ok(())
  } else {
    Err(
      ApiError::conflict("This client is not paired with the server API. Use a matching client.")
        .with_code("client.api_contract_mismatch")
        .with_details(json!({"expected": VERSION})),
    )
  }
}

pub(super) fn bearer_token(headers: &HeaderMap) -> Option<&str> {
  headers
    .get(axum::http::header::AUTHORIZATION)
    .and_then(|value| value.to_str().ok())
    .and_then(|value| value.strip_prefix("Bearer "))
}

fn authenticate(app: &App, headers: &HeaderMap) -> Result<(), ApiError> {
  if super::app_access::token(headers).is_some() {
    return Err(ApiError::unauthorized());
  }
  if let Some(token) = &app.bearer_token
    && !bearer_token(headers).is_some_and(|s| crate::utils::token::matches(token, s))
  {
    return Err(ApiError::unauthorized());
  }
  Ok(())
}

// A client need not know the contract it is asking to discover.
pub(super) async fn discovery(
  State(app): State<Arc<App>>,
  request: Request,
  next: Next,
) -> Response {
  if let Err(error) = authenticate(&app, request.headers()) {
    return error.into_response();
  }
  next.run(request).await
}

pub(super) async fn gate(State(app): State<Arc<App>>, request: Request, next: Next) -> Response {
  let mut request = request;
  let headers = request.headers();
  if headers.get_all(axum::http::header::AUTHORIZATION).iter().count() > 1 {
    return ApiError::unauthorized().into_response();
  }
  if let Some(key) = super::app_access::token(headers) {
    let Some(uri) = request.extensions().get::<axum::extract::OriginalUri>() else {
      return ApiError::unauthorized().into_response();
    };
    let caller = match super::app_access::authorize(&app, uri.0.path(), request.method(), key).await
    {
      Ok(caller) => caller,
      Err(err) => return err.into_response(),
    };
    if let Err(err) = require(headers) {
      return err.into_response();
    }
    request.extensions_mut().insert(caller);
  } else if !media_grant::authorized(&request, app.download_grant_key())
    && let Err(error) = authenticate(&app, headers).and_then(|()| require(headers))
  {
    return error.into_response();
  }
  next.run(request).await
}

/// Pair explicit operator clients even if routing finds no such endpoint on this server.
/// Non-operator callers still get the usual 404 for an unknown API path.
pub(super) async fn unmatched(State(app): State<Arc<App>>, headers: HeaderMap) -> ApiError {
  if headers.contains_key(HEADER)
    && let Err(error) = authenticate(&app, &headers).and_then(|()| require(&headers))
  {
    return error;
  }
  ApiError::not_found()
}
