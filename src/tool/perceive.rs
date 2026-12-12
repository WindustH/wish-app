//! Input selection only. The session supplies the actual deployment and byte budget.
use crate::{protocol::Tool, session::ToolCall};
use serde::Deserialize;
use serde_json::json;
use std::path::PathBuf;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Selection {
  pub path: PathBuf,
  pub start_s: Option<f64>,
  pub end_s: Option<f64>,
  pub pages: Option<Vec<u32>>,
}
impl Selection {
  pub fn whole(path: PathBuf) -> Self {
    Self { path, start_s: None, end_s: None, pages: None }
  }
  pub fn parse(call: &ToolCall) -> Result<Self, String> {
    let args = super::arguments::normalize(&call.arguments, &specification().input_schema)?;
    let item: Self = serde_json::from_value(args).map_err(|e| e.to_string())?;
    if let Some(pages) = &item.pages
      && (pages.is_empty()
        || pages.len() > 8
        || pages.contains(&0)
        || item.start_s.is_some()
        || item.end_s.is_some())
    {
      return Err("choose 1–8 one-based PDF pages, without a time range".into());
    }
    match (item.start_s, item.end_s) {
      (None, None) => (),
      (Some(a), Some(b)) if a.is_finite() && b.is_finite() && a >= 0.0 && b > a => (),
      _ => return Err("provide seconds 0 <= start_s < end_s together".into()),
    }
    Ok(item)
  }
}
pub(crate) fn specification() -> Tool {
  Tool {
    name: "perceive".into(),
    description: concat!(
      "Read a local image, PDF, audio or video as native input to this model. ",
      "Use an absolute path or $WISH_BLOB_ROOT/$WISH_BLOB_ID_0. ",
      "Images are normalized (2048px, 2 MiB; animated: first frame). ",
      "Other media require model and endpoint support. Prefer short clips (max 120s video, 600s audio). ",
      "PDF page selections are visual copies without a text layer. Originals are unchanged. ",
      "An omission notice is NOT perception."
    ).into(),
    input_schema: json!({
      "type":"object", "additionalProperties":false, "required":["path"],
      "properties":{
        "path":{"type":"string", "description":"Absolute file path or session alias."},
        "start_s":{"type":"number", "description":"Clip start in seconds, inclusive. Provide both times."},
        "end_s":{"type":"number", "description":"Clip end in seconds, exclusive."},
        "pages":{"type":"array", "items":{"type":"integer"}, "description":"PDF only: 1–8 page numbers starting at 1; omit for the original PDF."}
      }
    }),
  }
}
