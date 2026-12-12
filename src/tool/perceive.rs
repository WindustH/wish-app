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
    // Decode the shared wire shape here. Selection semantics depend on the file signature,
    // not the extension or which optional fields a provider happened to fill in.
    serde_json::from_value(args).map_err(|e| e.to_string())
  }
  pub fn validate_pdf(&self) -> Result<(), String> {
    if self.start_s.is_some() || self.end_s.is_some() {
      return Err("PDF accepts only path and optional pages; omit start_s and end_s".into());
    }
    if let Some(pages) = &self.pages
      && (pages.is_empty() || pages.len() > 8 || pages.contains(&0))
    {
      return Err(
        "PDF: choose 1–8 page numbers starting at 1, or omit pages for the whole PDF".into(),
      );
    }
    Ok(())
  }
  pub fn validate_av(&self) -> Result<(), String> {
    if self.pages.as_ref().is_some_and(|pages| !pages.is_empty()) {
      return Err(
        "audio/video accepts only path and optional start_s and end_s; omit pages".into(),
      );
    }
    match (self.start_s, self.end_s) {
      (None, None) => Ok(()),
      (Some(a), Some(b)) if a.is_finite() && b.is_finite() && a >= 0.0 && b > a => Ok(()),
      _ => {
        Err("audio/video: provide both times in seconds (0 <= start_s < end_s) or omit both".into())
      }
    }
  }
}
pub(crate) fn specification() -> Tool {
  Tool {
    name: "perceive".into(),
    description: concat!(
      "Read a local image, PDF, audio or video as native input to this model. ",
      r#"For images or whole files, pass only path, e.g. {"path":"$WISH_BLOB_ROOT/$WISH_BLOB_ID_0"}. "#,
      "Only add pages for a PDF selection, or start_s and end_s for an audio/video clip. ",
      "Images are normalized (2048px, 2 MiB; animated: first frame). ",
      "Other media require model and endpoint support. Prefer short clips (max 120s video, 600s audio). ",
      "PDF page selections are visual copies without a text layer. Originals are unchanged. ",
      "An omission notice is NOT perception."
    ).into(),
    input_schema: json!({
      "type":"object", "additionalProperties":false, "required":["path"],
      "properties":{
        "path":{"type":"string", "description":"Absolute file path or session alias."},
        "start_s":{"type":"number", "description":"Audio/video clips only: inclusive start in seconds. Requires end_s."},
        "end_s":{"type":"number", "description":"Audio/video clips only: exclusive end in seconds. Requires start_s."},
        "pages":{"type":"array", "items":{"type":"integer"}, "description":"PDF selection only: 1–8 page numbers starting at 1. Otherwise omit."}
      }
    }),
  }
}
