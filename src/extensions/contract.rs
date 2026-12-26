//! Leaf contracts used by suppliers. No lookup or dependency on bundled packages.
use super::shared::web_search::{SearchQuery, SearchResult};
use super::{
  image_runtime::ImageDriver,
  shared::read_codecs::{FetchCodec, SearchCodec},
};
use crate::mcp::read::Client;
use crate::protocol::Tool;
use serde_json::Value;

pub struct Package {
  pub id: &'static str,
  pub tools: &'static [&'static Registration],
  pub images: &'static [&'static dyn ImageDriver],
  pub search: &'static [&'static SearchCodec],
  pub fetch: &'static [&'static FetchCodec],
  pub presets: &'static str,
}

#[derive(Clone, Copy, PartialEq, Eq, Hash)]
pub enum Permission {
  ImageGeneration,
  AudioGeneration,
  WebSearch,
  WebFetch,
}
pub use super::invocation::Invocation;
#[derive(Clone, Copy)]
pub struct Registration {
  pub extension: &'static str,
  pub name: &'static str,
  pub summary: &'static str,
  pub tags: &'static [&'static str],
  pub service_presets: &'static [&'static str],
  /// Whether the supplier accepts a per-invocation model ID.
  pub model_override: bool,
  pub permission: Permission,
  pub specification: fn() -> Tool,
  pub examples: fn() -> Value,
  pub parse: fn(Value) -> Result<Invocation, String>,
}
impl Registration {
  pub fn tool(&self) -> Tool {
    let mut tool = (self.specification)();
    if self.model_override {
      tool.input_schema["properties"]["model"] = serde_json::json!({
        "type":"string", "minLength":1, "maxLength":256,
        "description":"Optional model ID for this invocation only. Overrides the selected service default without changing saved settings. Sent unchanged; upstream determines availability and access."
      });
    }
    tool
  }
}

/// Fixed MCP services declare their account binding and wire implementation
/// together. The application validates that binding, never selects a region.
#[derive(Clone, Copy)]
pub(crate) struct FixedRead {
  pub search_preset: &'static str,
  pub fetch_preset: &'static str,
  pub account: &'static str,
  pub search_endpoint: &'static str,
  pub search: SearchHandler,
  pub fetch: FetchHandler,
}
type SearchHandler =
  for<'a> fn(&'a Client, &'a str, &'a SearchQuery) -> Response<'a, Vec<SearchResult>>;
type FetchHandler =
  for<'a> fn(&'a Client, &'a str, &'a str, bool) -> Response<'a, (String, String)>;
type Response<'a, T> =
  futures_util::future::BoxFuture<'a, Result<T, crate::protocol::error::Error>>;
