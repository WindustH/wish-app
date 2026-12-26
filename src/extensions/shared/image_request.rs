//! Provider-independent image invocation inputs shared by tools, hosts and extensions.
use serde::Deserialize;
use serde_json::Value;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ImageRequest {
  pub prompt: String,
  #[serde(default)]
  pub model: Option<String>,
  #[serde(default)]
  pub options: serde_json::Map<String, Value>,
  #[serde(default)]
  pub images: Vec<String>,
  #[serde(default)]
  pub mask: Option<String>,
  #[serde(default)]
  pub markup: Option<String>,
  #[serde(default)]
  pub provider: Option<String>,
}
