//! Application-facing lookups over immutable extension registrations.
pub(crate) use super::contract::FixedRead;
pub use super::contract::{Permission, Registration};
use super::registry::{FIXED_READS, packages};

pub const DISCOVERY_TOOL: &str = "extension_tools";

pub(crate) fn fixed_search(preset: &str) -> Option<FixedRead> {
  FIXED_READS.iter().find(|r| r.search_preset == preset).copied()
}
pub(crate) fn fixed_fetch(preset: &str) -> Option<FixedRead> {
  FIXED_READS.iter().find(|r| r.fetch_preset == preset).copied()
}

pub fn presets(category: &str) -> Vec<serde_json::Value> {
  packages()
    .iter()
    .flat_map(|package| {
      let value: serde_json::Value =
        serde_json::from_str(package.presets).expect("valid extension presets");
      value[category].as_array().cloned().unwrap_or_default()
    })
    .collect()
}

/// Only structural checks: model IDs are owned by upstream services.
pub fn validate_model(model: &str) -> Result<(), String> {
  if model.trim().is_empty() || model.len() > 256 || model.chars().any(char::is_control) {
    Err("model must be a nonempty string of at most 256 bytes without control characters".into())
  } else {
    Ok(())
  }
}
pub fn registrations() -> &'static [Registration] {
  static ITEMS: std::sync::OnceLock<Vec<Registration>> = std::sync::OnceLock::new();
  ITEMS.get_or_init(|| {
    packages()
      .iter()
      .flat_map(|p| {
        p.tools.iter().map(|r| {
          assert_eq!(r.extension, p.id, "extension tool owner");
          **r
        })
      })
      .collect()
  })
}

pub fn find(name: &str) -> Option<&'static Registration> {
  registrations().iter().find(|registration| registration.name == name)
}
pub fn is_tool(name: &str) -> bool {
  name == DISCOVERY_TOOL || find(name).is_some()
}
