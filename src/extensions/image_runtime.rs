//! Optional image runner contract. Each supplier opts in and owns all format decisions.

pub use super::shared::images::*;
use crate::protocol::{
  attempt::Call,
  endpoint::{Credentials, Draft},
  error::Error,
};
use serde_json::{Map, Value};
pub type Parameters = Map<String, Value>;
pub trait ImageDriver: Sync {
  fn id(&self) -> &'static str;
  /// Only a verified provider rejection of the initial POST may clear uncertainty.
  /// Never include untrusted response text or credentials in this message.
  fn rejection(&self, _status: u16, _body: &[u8]) -> Option<String> {
    None
  }
  fn subscription(&self) -> bool {
    false
  }
  fn max_output_images(&self) -> u64 {
    8
  }
  fn capabilities(&self, _model: &str) -> ImageCapabilities {
    Default::default()
  }
  fn credentials_ready(&self, credentials: &Credentials) -> bool;
  fn call(
    &self,
    base: &str,
    path: &str,
    credentials: &Credentials,
    draft: Draft,
  ) -> Result<Call, Error>;
  fn submission(&self, model: &str, prompt: &str, parameters: &Parameters) -> Result<Draft, Error>;
  fn decode(&self, body: &Value) -> Result<ImageReply, Error>;
  fn validate_configuration(&self, model: &str, parameters: &Parameters) -> Result<(), Error> {
    self.validate(model, parameters)
  }
  fn validate(&self, _model: &str, _parameters: &Parameters) -> Result<(), Error> {
    Ok(())
  }
  fn merge_options(
    &self,
    model: &str,
    mut defaults: Parameters,
    options: &Parameters,
  ) -> Result<Parameters, Error> {
    defaults.extend(options.clone());
    self.validate(model, &defaults)?;
    Ok(defaults)
  }
  fn with_images(
    &self,
    model: &str,
    prompt: &str,
    parameters: &Parameters,
    images: &[ReferenceInput],
    overlay: Option<&EditOverlay>,
  ) -> Result<Draft, Error> {
    if !images.is_empty() || overlay.is_some() {
      return Err(Error::Build("extension does not support these image inputs".into()));
    }
    self.submission(model, prompt, parameters)
  }
  fn prepare(
    &self,
    _model: &str,
    _parameters: &Parameters,
    _images: &mut Vec<ReferenceInput>,
    overlay: Option<EditOverlay>,
  ) -> Result<Option<EditOverlay>, String> {
    Ok(overlay)
  }
}
pub use super::shared::image_request::ImageRequest;
