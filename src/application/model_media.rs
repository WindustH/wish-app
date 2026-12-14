//! Session-scoped native media. Prepare immutable inputs once; evaluate admission on
//! each request, including incremental prefixes, without revisiting any live path.
mod prepare;
use super::provider::Provider;
use crate::{
  protocol::{
    ContentBlock,
    error::Error,
    model_use::{
      ModelUseProtocol as Wire,
      mode::{
        ChatCompletionApiCompatMode as Chat, MessagesApiCompatMode as Messages, ResponsesDeployment,
      },
    },
  },
  storage::{blobs, management::ManagementStore},
};
pub(super) use prepare::{prepare, signature};
use serde_json::{Value, json};
use std::{path::Path, sync::Arc};

// Deliberately conservative Wish inline limits, NOT claims about every vendor's maximum.
const MAX_ITEM: usize = 8 * 1024 * 1024;
const MAX_REQUEST: usize = 16 * 1024 * 1024; // Base64, leaves room for JSON, tools, text.
const MAX_VIDEO: u32 = 120;
const MAX_AUDIO: u32 = 600;
const MAX_PAGES: u32 = 32;
#[derive(Clone, Copy, PartialEq)]
enum Kind {
  Pdf,
  Audio,
  Video,
}
impl Kind {
  fn id(self) -> &'static str {
    match self {
      Self::Pdf => "document",
      Self::Audio => "audio",
      Self::Video => "video",
    }
  }
  fn limit(self) -> u32 {
    match self {
      Self::Pdf => MAX_PAGES,
      Self::Audio => MAX_AUDIO,
      Self::Video => MAX_VIDEO,
    }
  }
  fn from_mime(mime: &str) -> Option<Self> {
    match mime {
      "application/pdf" => Some(Self::Pdf),
      "audio/wav" | "audio/mpeg" | "audio/flac" => Some(Self::Audio),
      "video/mp4" => Some(Self::Video),
      _ => None,
    }
  }
}
#[derive(Clone)]
pub(super) struct Policy {
  scope: String,
  wire: Wire,
  model: String,
  modes: Vec<String>,
  probe_audio: bool,
}
impl Policy {
  pub(super) fn new(provider: &Provider, model: &str) -> Self {
    let c = &provider.config;
    let modes = c
      .models
      .get(model)
      .and_then(|v| v["input_modalities"].as_array())
      .into_iter()
      .flatten()
      .filter_map(Value::as_str)
      .map(str::to_owned)
      .collect();
    let scope = blobs::blob_id(
      json!([provider.id, c.protocol, c.base_url, c.path, c.effective_credential_ids()])
        .to_string()
        .as_bytes(),
    );
    Self {
      scope,
      wire: provider.client.get_model_use_protocol(),
      model: model.into(),
      modes,
      probe_audio: false,
    }
  }
  // An explicit tool call may try native audio even when the catalog omits it.
  // File attachments still require declared support. Neither bypasses the encoder check.
  pub(super) fn for_perception(mut self) -> Self {
    self.probe_audio = true;
    self
  }
  fn declared(&self, k: Kind) -> bool {
    self.modes.iter().any(|s| s == k.id())
  }
  // A probe is authorized for the selected model only, not a sibling on the same route.
  fn audio_probe_scope(&self) -> String {
    blobs::blob_id(json!(["perceive.audio", self.scope, self.model]).to_string().as_bytes())
  }
  fn supports(&self, k: Kind) -> Result<(), &'static str> {
    if !(self.declared(k) || self.probe_audio && k == Kind::Audio) {
      return Err("native input is not enabled for this model; check its input modalities");
    }
    let supported = match self.wire {
      Wire::GoogleGenerateContent
      | Wire::GoogleVertexGenerateContent
      | Wire::GoogleInteractions => true,
      Wire::GoogleAntigravityGenerateContent => self.model.starts_with("gemini-"),
      Wire::OpenAiResponses(m) => match m.deployment {
        ResponsesDeployment::Codex => k == Kind::Audio,
        ResponsesDeployment::Platform => k == Kind::Pdf,
      },
      Wire::OpenAiChat(Chat::Official | Chat::Compatible) => k == Kind::Audio,
      Wire::AnthropicMessages(Messages::Official) | Wire::BedrockConverse => k == Kind::Pdf,
      _ => false,
    };
    supported.then_some(()).ok_or("this deployment has no native input route for this format")
  }
  // Containers such as MP4 and WebM can contain just audio. The bounded
  // decoder checks the actual tracks and the exact route before admission.
  pub(super) fn may_prepare(&self, mime: &str) -> bool {
    if mime == "application/pdf" {
      self.supports(Kind::Pdf).is_ok()
    } else {
      (mime.starts_with("audio/")
        || mime.starts_with("video/")
        || mime == "application/octet-stream")
        && (self.supports(Kind::Audio).is_ok() || self.supports(Kind::Video).is_ok())
    }
  }
  fn max_bytes(&self) -> usize {
    if matches!(self.wire, Wire::BedrockConverse) { 4_500_000 } else { MAX_ITEM }
  }
  fn accepts(&self, mime: &str, bytes: usize, units: u32) -> Result<Kind, &'static str> {
    let k = Kind::from_mime(mime).ok_or("unsupported native format")?;
    self.supports(k)?;
    if bytes == 0 || bytes > self.max_bytes() || units == 0 || units > k.limit() {
      return Err("native input exceeds budget; select fewer pages or a shorter clip");
    }
    if mime == "audio/flac" && !self.flac() {
      return Err("this audio route requires MP3 or WAV");
    }
    Ok(k)
  }
  fn flac(&self) -> bool {
    matches!(
      self.wire,
      Wire::GoogleGenerateContent
        | Wire::GoogleVertexGenerateContent
        | Wire::GoogleInteractions
        | Wire::GoogleAntigravityGenerateContent
    )
  }
}
#[derive(Default)]
pub(super) struct Budget {
  documents: u32,
  pages: u32,
  audio: u32,
  video: u32,
  items: u32,
}
impl Budget {
  pub(super) fn reserve(
    &mut self,
    policy: &Policy,
    block: &ContentBlock,
    remaining: &mut usize,
  ) -> Result<(), &'static str> {
    let ContentBlock::MediaRef { provider, mime_type, byte_count, units, .. } = block else {
      return Ok(());
    };
    let probe;
    let policy = if *provider == policy.scope {
      policy
    } else if Kind::from_mime(mime_type) == Some(Kind::Audio)
      && *provider == policy.audio_probe_scope()
    {
      probe = policy.clone().for_perception();
      &probe
    } else {
      return Err("provider or model changed; request a fresh perception if authorized");
    };
    let k = policy.accepts(mime_type, *byte_count, *units)?;
    let wire = byte_count.div_ceil(3) * 4;
    if wire > *remaining || self.items >= 8 {
      return Err("combined media limit reached; select fewer items or a smaller range");
    }
    match k {
      Kind::Pdf if self.documents < 5 && self.pages + units <= MAX_PAGES => {
        self.documents += 1;
        self.pages += units;
      }
      Kind::Audio if self.audio + units <= MAX_AUDIO => self.audio += units,
      Kind::Video if self.video == 0 => self.video = *units,
      _ => return Err("combined page, duration or video count limit reached"),
    }
    self.items += 1;
    *remaining -= wire;
    Ok(())
  }
  pub(super) fn bytes() -> usize {
    MAX_REQUEST
  }
}
pub(super) struct Prepared {
  bytes: Vec<u8>,
  mime: &'static str,
  units: u32,
  label: String,
  details: Value,
}
impl Prepared {
  pub(super) async fn store(
    self,
    db: &Arc<ManagementStore>,
    owner: &str,
    dir: &Path,
    policy: &Policy,
  ) -> Result<(ContentBlock, Value), String> {
    let Self { bytes, mime, units, label, mut details } = self;
    let kind = policy.accepts(mime, bytes.len(), units).map_err(str::to_owned)?;
    let scope = if kind == Kind::Audio && !policy.declared(kind) {
      policy.audio_probe_scope()
    } else {
      policy.scope.clone()
    };
    let (db, owner, dir) = (db.clone(), owner.to_owned(), dir.to_owned());
    crate::utils::blocking::io(move || {
      let path = blobs::save_input_bytes(&db, &owner, &dir, &bytes).map_err(|e| e.to_string())?;
      let id = blobs::blob_id(&bytes);
      super::env_aliases::Aliases::open(&dir)
        .and_then(|a| a.blob(&id))
        .map_err(|e| e.to_string())?;
      details["kind"] = json!(kind.id());
      details["mime_type"] = json!(mime);
      details["byte_count"] = json!(bytes.len());
      details["summary"] = json!(label);
      details["session_path"] = json!(path);
      Ok((
        ContentBlock::MediaRef {
          provider: scope,
          mime_type: mime.into(),
          blob_id: id,
          byte_count: bytes.len(),
          units,
          label,
        },
        details,
      ))
    })
    .await
    .map_err(|e| e.to_string())?
  }
}

/// A malformed clip, codec error or transient provider failure is not a capability verdict.
pub(super) fn rejects_audio_input(error: &Error) -> bool {
  let Error::Upstream { status: None | Some(400 | 422), code, message, .. } = error else {
    return false;
  };
  if matches!(
    code.as_deref(),
    Some(
      "audio_input_not_supported"
        | "input_audio_not_supported"
        | "audio_not_supported"
        | "unsupported_audio_input"
    )
  ) {
    return true;
  }
  // Some Responses gateways report an invalid enum value rather than a model error.
  let message = message.to_ascii_lowercase().replace(['\'', '"', '`'], "");
  let message = message.trim_end_matches(['.', ' ', '\n']);
  [
    "audio input is not supported",
    "audio inputs are not supported",
    "audio input is not enabled for this model",
    "input_audio is only supported by certain models",
    "input_audio is not supported",
    "input_audio content type is not supported",
    "unsupported content type: input_audio",
    "invalid value: input_audio. supported values",
  ]
  .iter()
  .any(|phrase| message.contains(phrase))
    || ["does not support audio", "does not support audio input", "does not support audio inputs"]
      .iter()
      .any(|phrase| message.ends_with(phrase))
}
