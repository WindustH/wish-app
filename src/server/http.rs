//! The HTTP API: the routes, and the layers every request passes - the checks a server without a
//! token makes (see [`web`]), cross-origin rules and the bearer token. Everything lives under
//! `/api` except the unauthenticated `/health` and `/version`; other paths are the web app's.
mod api_contract;
mod app_access;
mod archives;
mod ask;
mod bridge;
mod browser;
mod conditional;
mod config;
pub(crate) mod content;
mod directories;
mod folders;
mod history;
mod image_preview;
mod library;
mod manage;
mod mcp;
mod media_grant;
mod naming;
mod pdf_preview;
mod peers;
mod providers;
mod routes;
mod search;
mod sessions;
mod skills;
mod sse;
mod status;
mod storage;
mod tasks;
mod terminal;
pub mod tool_commands;
mod usage;
mod website;
use crate::application::{app::App, presets};
use crate::server::{
  browser_login, copilot_login,
  web::{self, WebFront},
};
use axum::{
  Json, Router,
  extract::{Request, State},
  http::{HeaderValue, Method, StatusCode, header},
  middleware::{self, Next},
  response::{IntoResponse, Response},
  routing::{delete, get, patch, post, put},
};
use serde_json::{Value, json};
use std::sync::Arc;

pub fn build_router(app: Arc<App>, front: Arc<WebFront>) -> Router {
  let preview_proxy = website::Proxy::new(app.clone());
  let discovery = Router::new()
    .route("/version", get(version))
    .route_layer(middleware::from_fn_with_state(app.clone(), api_contract::discovery));
  let apis = Router::new()
    .nest("/api", routes::api(&app).merge(discovery).fallback(api_contract::unmatched))
    .layer(middleware::from_fn(compress_json))
    .layer(axum::extract::DefaultBodyLimit::max(32 * 1024 * 1024));
  Router::new()
    .merge(apis)
    .route("/health", get(|| async { Json(json!({"status":"ok"})) }))
    .route("/version", get(version))
    .fallback({
      let front = front.clone();
      move |request: Request| async move { web::serve(&front, request).await }
    })
    .layer(middleware::from_fn_with_state(app.clone(), cross_origin))
    .layer(middleware::from_fn_with_state(front, web::guard))
    .layer(middleware::from_fn_with_state(preview_proxy, website::dispatch))
    .with_state(app)
}
async fn version() -> impl IntoResponse {
  (
    [(header::CACHE_CONTROL, "no-store")],
    Json(json!({
      "name": "wish",
      "version": env!("CARGO_PKG_VERSION"),
      "api_contract": api_contract::VERSION,
      "auto_perceive": true,
      "immediate_input": true,
      "script_engine":crate::application::script::AVAILABLE,
    })),
  )
}
/// Pages from other origins may call a server that requires a token: they cannot
/// act without knowing it. A server without one answers its own origin only, so
/// an arbitrary web page cannot drive a local agent through the visitor's browser.
async fn cross_origin(State(app): State<Arc<App>>, request: Request, next: Next) -> Response {
  if app.bearer_token.is_none() || !request.headers().contains_key(header::ORIGIN) {
    return next.run(request).await;
  }
  let preflight = request.method() == Method::OPTIONS
    && request.headers().contains_key(header::ACCESS_CONTROL_REQUEST_METHOD);
  let private_network = request.headers().contains_key("access-control-request-private-network");
  let mut response =
    if preflight { StatusCode::NO_CONTENT.into_response() } else { next.run(request).await };
  let headers = response.headers_mut();
  headers.insert(header::ACCESS_CONTROL_ALLOW_ORIGIN, HeaderValue::from_static("*"));
  if preflight {
    headers.insert(
      header::ACCESS_CONTROL_ALLOW_METHODS,
      HeaderValue::from_static("GET, HEAD, POST, PUT, PATCH, DELETE"),
    );
    headers.insert(
      header::ACCESS_CONTROL_ALLOW_HEADERS,
      HeaderValue::from_static(
        "authorization, content-type, if-match, last-event-id, x-wish-api-contract",
      ),
    );
    headers.insert(header::ACCESS_CONTROL_MAX_AGE, HeaderValue::from_static("600"));
    // Chrome asks before a public page reaches a server on a private address.
    if private_network {
      headers.insert("access-control-allow-private-network", HeaderValue::from_static("true"));
    }
  }
  if headers.contains_key(image_preview::WIDTH) {
    headers.append(
      header::ACCESS_CONTROL_EXPOSE_HEADERS,
      HeaderValue::from_static(image_preview::EXPOSED_HEADERS),
    );
  }
  response
}
const GZIP_MIN_BYTES: usize = 1024;
const GZIP_CPU_POOL_BYTES: usize = 64 * 1024;
const GZIP_MAX_BODY_BYTES: usize = 64 * 1024 * 1024;

async fn compress_json(request: Request, next: Next) -> Response {
  use axum::body::HttpBody as _;
  let want_gzip = accepts_gzip(request.headers());
  let head = request.method() == Method::HEAD;
  let response = next.run(request).await;
  if !want_gzip || head || !is_compressible_json(&response) {
    return response;
  }
  let (mut parts, body) = response.into_parts();
  // A range reply describes selected bytes of the stored representation, an attachment is saved
  // as produced, and a body without a known bounded size is a stream. Compressing any of them
  // would change the bytes the client asked for, or buffer a stream that has no end in sight.
  if parts.status == StatusCode::PARTIAL_CONTENT
    || parts.headers.contains_key(header::CONTENT_RANGE)
    || parts.headers.contains_key(header::CONTENT_DISPOSITION)
  {
    return Response::from_parts(parts, body);
  }
  if !body.size_hint().exact().is_some_and(|length| length <= GZIP_MAX_BODY_BYTES as u64) {
    return Response::from_parts(parts, body);
  }
  let Ok(bytes) = axum::body::to_bytes(body, GZIP_MAX_BODY_BYTES).await else {
    return StatusCode::INTERNAL_SERVER_ERROR.into_response();
  };
  if bytes.len() < GZIP_MIN_BYTES {
    return Response::from_parts(parts, axum::body::Body::from(bytes));
  }
  let compressed = if bytes.len() >= GZIP_CPU_POOL_BYTES {
    let raw = bytes.clone();
    crate::utils::blocking::cpu(move || gzip_bytes(&raw)).await.ok().and_then(|res| res.ok())
  } else {
    gzip_bytes(&bytes).ok()
  };
  let Some(compressed) = compressed.filter(|out| out.len() < bytes.len()) else {
    return Response::from_parts(parts, axum::body::Body::from(bytes));
  };
  parts.headers.insert(header::CONTENT_ENCODING, HeaderValue::from_static("gzip"));
  parts.headers.insert(header::CONTENT_LENGTH, HeaderValue::from(compressed.len()));
  append_vary(&mut parts.headers, "Accept-Encoding");
  Response::from_parts(parts, axum::body::Body::from(compressed))
}

fn accepts_gzip(headers: &axum::http::HeaderMap) -> bool {
  for value in headers.get_all(header::ACCEPT_ENCODING) {
    let Ok(text) = value.to_str() else { continue };
    for item in text.split(',') {
      let mut parts = item.split(';');
      let Some(encoding) = parts.next().map(str::trim) else { continue };
      if !encoding.eq_ignore_ascii_case("gzip") {
        continue;
      }
      let mut q = 1.0_f32;
      for param in parts {
        let param = param.trim();
        if let Some(raw_q) = param.strip_prefix("q=").or_else(|| param.strip_prefix("Q="))
          && let Ok(parsed) = raw_q.trim().parse::<f32>()
        {
          q = parsed;
        }
      }
      if q > 0.0 {
        return true;
      }
    }
  }
  false
}

fn is_compressible_json(response: &Response) -> bool {
  let status = response.status();
  if status.is_informational()
    || status == StatusCode::NO_CONTENT
    || status == StatusCode::NOT_MODIFIED
  {
    return false;
  }
  if response.headers().contains_key(header::CONTENT_ENCODING) {
    return false;
  }
  let Some(content_type) =
    response.headers().get(header::CONTENT_TYPE).and_then(|v| v.to_str().ok())
  else {
    return false;
  };
  content_type
    .split(';')
    .next()
    .is_some_and(|mime| mime.trim().eq_ignore_ascii_case("application/json"))
}

fn gzip_bytes(bytes: &[u8]) -> std::io::Result<Vec<u8>> {
  use flate2::{Compression, write::GzEncoder};
  use std::io::Write;
  let mut encoder = GzEncoder::new(Vec::with_capacity(bytes.len() / 2), Compression::fast());
  encoder.write_all(bytes)?;
  encoder.finish()
}

fn append_vary(headers: &mut axum::http::HeaderMap, token: &'static str) {
  let already = headers
    .get_all(header::VARY)
    .iter()
    .filter_map(|v| v.to_str().ok())
    .flat_map(|s| s.split(','))
    .any(|item| item.trim().eq_ignore_ascii_case(token));
  if already {
    return;
  }
  if let Some(existing) = headers.get(header::VARY).and_then(|v| v.to_str().ok())
    && let Ok(merged) = HeaderValue::from_str(&format!("{existing}, {token}"))
  {
    headers.insert(header::VARY, merged);
    return;
  }
  headers.insert(header::VARY, HeaderValue::from_static(token));
}
