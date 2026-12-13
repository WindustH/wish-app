//! Stable provider selection and live discovery for service-backed tools.
use serde::Serialize;

#[derive(Serialize)]
pub struct Provider {
  pub id: String,
  pub name: String,
  pub preset: String,
  pub model: Option<String>,
  #[serde(skip_serializing_if = "Option::is_none")]
  pub mask_editing: Option<bool>,
  #[serde(skip_serializing_if = "Option::is_none")]
  pub markup_editing: Option<bool>,
  #[serde(skip_serializing_if = "Option::is_none")]
  pub image_required: Option<bool>,
  #[serde(skip_serializing_if = "Option::is_none")]
  pub reference_images: Option<bool>,
  #[serde(skip_serializing_if = "Option::is_none")]
  pub precise_references: Option<bool>,
  #[serde(skip_serializing_if = "Option::is_none")]
  pub image_options: Option<&'static [&'static str]>,
  pub enabled: bool,
  /// Local configuration/credential readiness, not a remote health or quota check.
  pub available: bool,
}
#[derive(Serialize)]
pub struct Catalog {
  pub default_order: Vec<String>,
  pub providers: Vec<Provider>,
  pub failure_policy: &'static str,
}
impl Catalog {
  /// One eligibility rule for shortcuts, discovery and explicit invocation.
  pub fn available(&self) -> impl Iterator<Item = &Provider> {
    self
      .default_order
      .iter()
      .filter_map(|id| self.providers.iter().find(|p| &p.id == id && p.enabled && p.available))
  }
}
