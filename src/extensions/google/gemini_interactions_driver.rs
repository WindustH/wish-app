//! Supplier-owned image execution, preparation and capability policy.
use crate::extensions::image_runtime::*;
use crate::protocol::{
  attempt::Call,
  endpoint::{Credentials, Draft},
  error::Error,
};
use serde_json::Value;
pub struct GeminiInteractionsImages;
pub static DRIVER: GeminiInteractionsImages = GeminiInteractionsImages;
impl ImageDriver for GeminiInteractionsImages {
  fn validate_configuration(&self, model: &str, parameters: &Parameters) -> Result<(), Error> {
    self.submission(model, "validation", parameters)?;
    self.validate(model, parameters)
  }
  fn id(&self) -> &'static str {
    "gemini_interactions"
  }
  fn credentials_ready(&self, c: &Credentials) -> bool {
    super::endpoint::ready(c)
  }
  fn call(
    &self,
    base: &str,
    path: &str,
    credentials: &Credentials,
    draft: Draft,
  ) -> Result<Call, Error> {
    let mut call = super::endpoint::call(base, path, credentials, draft)?;
    call.headers.push(("Api-Revision".into(), "2026-05-20".into()));
    Ok(call)
  }
  fn rejection(&self, status: u16, body: &[u8]) -> Option<String> {
    if !matches!(status, 400 | 401 | 403 | 404 | 429) {
      return None;
    }
    let payload: Value = serde_json::from_slice(body).ok()?;
    // Interactions uses string error.code, while Google RPC envelopes use
    // numeric code with a symbolic status. Only expose allowlisted facts.
    let error = payload.get("error")?;
    let code = error["code"].as_str().or_else(|| error["status"].as_str())?;
    let reason = match (status, code) {
      (400, "invalid_request" | "INVALID_ARGUMENT") => "check model and request parameters",
      (401, "unauthenticated" | "UNAUTHENTICATED") => "check provider credentials",
      (403, "permission_denied" | "PERMISSION_DENIED") => "check API and model access",
      (404, "not_found" | "NOT_FOUND") => "check endpoint and model availability",
      (429, "too_many_requests" | "RESOURCE_EXHAUSTED") => {
        if error["message"]
          .as_str()
          .is_some_and(|text| text.contains("(limit: 0 input tokens per minute on Free Tier)"))
        {
          "Free Tier allows 0 input tokens per minute for this model. Check the project's billing tier and quota in Google AI Studio. Waiting or retrying will not help"
        } else {
          "check rate limits and quota in Google AI Studio"
        }
      }
      _ => return None,
    };
    Some(format!("Gemini Interactions rejected image request: HTTP {status} {code}; {reason}"))
  }
  fn submission(&self, model: &str, prompt: &str, parameters: &Parameters) -> Result<Draft, Error> {
    super::interactions::with_images(model, prompt, parameters, &[])
  }
  fn decode(
    &self,
    body: &Value,
    _current_url: &str,
    _result_url: Option<&str>,
  ) -> Result<ImageReply, Error> {
    crate::extensions::google::interactions::decode(body)
  }
  fn capabilities(&self, model: &str) -> ImageCapabilities {
    super::interactions::capabilities(model)
  }
  fn with_images(
    &self,
    model: &str,
    prompt: &str,
    parameters: &Parameters,
    images: &[ReferenceInput],
    _references: &[PreciseReference],
    _overlay: Option<&EditOverlay>,
  ) -> Result<Draft, Error> {
    super::interactions::with_images(model, prompt, parameters, images)
  }
}
