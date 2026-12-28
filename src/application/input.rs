//! Ordered user content. Editor tokens refer to session-local uploaded resources;
//! original text and the display order remain in metadata for queue editing.
use crate::{
  application::error::ApplicationError,
  protocol::{ContentBlock, Message},
  session::InputMode,
  storage::{
    management::{ManagementStore, resources::ResourceKind},
    resources::{self, is_resource_id},
  },
};
use base64::Engine;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{collections::HashSet, path::Path, sync::Arc};

const MAX_JS_SAFE_INT: u64 = 9_007_199_254_740_991;

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ReferenceRegion {
  pub x: f64,
  pub y: f64,
  pub width: f64,
  pub height: f64,
  #[serde(rename = "sourceWidth")]
  pub source_width: f64,
  #[serde(rename = "sourceHeight")]
  pub source_height: f64,
  pub unit: String,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct InputReference {
  pub id: String,
  pub session: String,
  pub source: String,
  pub label: String,
  pub text: String,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub seq: Option<u64>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub block: Option<u64>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub start: Option<u64>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub end: Option<u64>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub resource: Option<String>,
  #[serde(default, skip_serializing_if = "Option::is_none", rename = "fileName")]
  pub file_name: Option<String>,
  #[serde(default, skip_serializing_if = "Option::is_none", rename = "lineStart")]
  pub line_start: Option<u64>,
  #[serde(default, skip_serializing_if = "Option::is_none", rename = "lineEnd")]
  pub line_end: Option<u64>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub version: Option<String>,
  #[serde(default, skip_serializing_if = "Option::is_none", rename = "imageId")]
  pub image_id: Option<String>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub page: Option<u64>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub time: Option<f64>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub region: Option<ReferenceRegion>,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Attachment {
  pub id: String,
  pub kind: String,
  #[serde(default, skip_serializing_if = "std::ops::Not::not")]
  pub perceive: bool,
  /// Best effort only. Existing explicit perception stays strict; omission stays reference-only.
  #[serde(default, skip_serializing_if = "std::ops::Not::not")]
  pub auto_perceive: bool,
  pub name: Option<String>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  byte_count: Option<usize>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  dimensions: Option<(u32, u32)>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub placeholder: Option<String>,
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Input {
  #[serde(default, skip_serializing)]
  pub request_id: Option<String>,
  // Omitted and explicit steer share the same request fingerprint as older clients.
  #[serde(default, skip_serializing_if = "InputMode::is_default")]
  pub mode: InputMode,
  pub text: String,
  #[serde(default)]
  pub attachments: Vec<Attachment>,
  #[serde(default, skip_serializing_if = "Vec::is_empty")]
  pub references: Vec<InputReference>,
  #[serde(default)]
  pub metadata: Value,
}
#[derive(Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
enum Part {
  Text { text: String },
  Attachment { index: usize },
  Reference { index: usize },
}
fn validate_references(owner: &str, references: &[InputReference]) -> Result<(), ApplicationError> {
  if references.len() > 8 {
    return Err(ApplicationError::invalid("at most 8 references are allowed per message"));
  }
  let mut ids = HashSet::new();
  for r in references {
    if !is_resource_id(&r.id) || !ids.insert(r.id.as_str()) {
      return Err(ApplicationError::invalid("invalid or duplicate reference id"));
    }
    if r.session != owner {
      return Err(ApplicationError::invalid("reference session does not match target session"));
    }
    if r.source.is_empty()
      || r.source.len() > 128
      || !r.source.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
    {
      return Err(ApplicationError::invalid("invalid reference source"));
    }
    if r.label.len() > 2048 || r.text.encode_utf16().count() > 16000 {
      return Err(ApplicationError::invalid("reference label or text exceeds limit"));
    }
    if r.resource.as_deref().is_some_and(|id| !is_resource_id(id)) {
      return Err(ApplicationError::invalid("invalid reference resource id"));
    }
    if r.image_id.as_deref().is_some_and(|id| !is_resource_id(id)) {
      return Err(ApplicationError::invalid("invalid reference image id"));
    }
    if r.seq.is_some_and(|v| v > MAX_JS_SAFE_INT) || r.block.is_some_and(|v| v > MAX_JS_SAFE_INT) {
      return Err(ApplicationError::invalid("invalid reference message coordinate"));
    }
    match (r.start, r.end) {
      (Some(a), Some(b)) if a <= b && b <= MAX_JS_SAFE_INT => {}
      (None, None) => {}
      _ => return Err(ApplicationError::invalid("invalid reference source range")),
    }
    match (r.line_start, r.line_end) {
      (Some(a), Some(b)) if a > 0 && a <= b && b <= MAX_JS_SAFE_INT => {}
      (None, None) => {}
      _ => return Err(ApplicationError::invalid("invalid reference line range")),
    }
    if r.time.is_some_and(|t| !t.is_finite() || t < 0.0) {
      return Err(ApplicationError::invalid("invalid reference timestamp"));
    }
    if let Some(region) = &r.region {
      let coords = [
        region.x,
        region.y,
        region.width,
        region.height,
        region.source_width,
        region.source_height,
      ];
      if !matches!(region.unit.as_str(), "px" | "pt")
        || coords.iter().any(|v| !v.is_finite() || *v < 0.0)
      {
        return Err(ApplicationError::invalid("invalid reference region"));
      }
    }
  }
  Ok(())
}
fn ordered_parts(input: &Input) -> Result<Vec<Part>, ApplicationError> {
  #[derive(Clone, Copy)]
  enum TokenKind {
    Attachment(usize),
    Reference(usize),
  }
  let mut tokens = HashSet::new();
  let mut occurrences: Vec<(usize, usize, TokenKind)> = Vec::new();
  for (index, attachment) in input.attachments.iter().enumerate() {
    if let Some(token) = &attachment.placeholder {
      let prefix = format!("<{}-", attachment.kind);
      let digest = token.strip_prefix(&prefix).and_then(|s| s.strip_suffix('>'));
      if !matches!(attachment.kind.as_str(), "image" | "file")
        || !digest.is_some_and(|s| is_resource_id(s) && s == attachment.id)
        || !tokens.insert(token.clone())
      {
        return Err(ApplicationError::invalid("invalid or duplicate attachment placeholder"));
      }
      for (offset, _) in input.text.match_indices(token) {
        occurrences.push((offset, token.len(), TokenKind::Attachment(index)));
      }
    }
  }
  let mut placed_references = HashSet::new();
  for (index, reference) in input.references.iter().enumerate() {
    let token = format!("<reply-{}>", reference.id);
    if !tokens.insert(token.clone()) {
      return Err(ApplicationError::invalid("duplicate reference placeholder"));
    }
    for (offset, _) in input.text.match_indices(&token) {
      occurrences.push((offset, token.len(), TokenKind::Reference(index)));
      placed_references.insert(index);
    }
  }
  occurrences.sort_unstable_by_key(|item| item.0);
  let mut parts = Vec::new();
  let mut offset = 0;
  for (start, length, kind) in occurrences {
    if start > offset {
      parts.push(Part::Text { text: input.text[offset..start].into() });
    }
    match kind {
      TokenKind::Attachment(index) => parts.push(Part::Attachment { index }),
      TokenKind::Reference(index) => parts.push(Part::Reference { index }),
    }
    offset = start + length;
  }
  if offset < input.text.len() {
    parts.push(Part::Text { text: input.text[offset..].into() });
  }
  // Older clients attach images without editor tokens; preserve their order.
  for (index, attachment) in input.attachments.iter().enumerate() {
    if attachment.placeholder.is_none() {
      parts.push(Part::Attachment { index });
    }
  }
  // Direct API callers may supply references without inline `<reply-...>` tokens.
  for index in 0..input.references.len() {
    if !placed_references.contains(&index) {
      parts.push(Part::Reference { index });
    }
  }
  Ok(parts)
}

async fn render_reference(
  management: &Arc<ManagementStore>,
  owner: &str,
  resource_dir: &Path,
  reference: &InputReference,
  uses: usize,
  expanded_bytes: &mut usize,
) -> Result<Vec<ContentBlock>, ApplicationError> {
  let file_spec = if let Some(resource_id) = &reference.resource {
    let db = management.clone();
    let owner_id = owner.to_owned();
    let id = resource_id.clone();
    let directory = resource_dir.to_path_buf();
    super::error::blocking(move || {
      let Some(record) = db.get_resource(&owner_id, &id)? else {
        return Ok(Some(format!("file={id}")));
      };
      let aliases = super::env_aliases::Aliases::open(&directory)?;
      let alias = aliases.resource(&id)?;
      let spec = match record.kind {
        ResourceKind::Website => match record.url {
          Some(url) => format!("file={alias}; url={}", json!(url)),
          None => format!("file={alias}"),
        },
        ResourceKind::Link => match record.source_path {
          Some(path) => format!("file={alias}; path={}", json!(path)),
          None => format!("file={alias}"),
        },
        ResourceKind::File => format!("file={alias}"),
      };
      Ok(Some(spec))
    })
    .await?
  } else {
    None
  };

  if let Some(region) = &reference.region {
    let target = file_spec.unwrap_or_else(|| "browser viewport".to_owned());
    let page = reference.page.map(|p| format!("; page={p}")).unwrap_or_default();
    let time = reference.time.map(|t| format!("; time={t}s")).unwrap_or_default();
    let region_json = serde_json::to_string(region).map_err(ApplicationError::internal)?;
    let mut blocks = vec![ContentBlock::Text {
      text: format!(
        "[Reference: {}; {target}{page}{time}; coordinates(top-left, {})={region_json}; the following image is the selected region.]\n",
        reference.label, region.unit
      ),
    }];
    if let Some(image_id) = &reference.image_id {
      let resource = resources::read_description(management, owner, resource_dir, image_id).await?;
      *expanded_bytes =
        expanded_bytes.saturating_add(resource.byte_count.saturating_mul(uses.max(1)));
      if *expanded_bytes > 128 * 1024 * 1024 {
        return Err(ApplicationError::invalid("expanded input images exceed 128 MiB"));
      }
      if !resource.mime_type.starts_with("image/") {
        return Err(ApplicationError::invalid("reference image is not a supported image"));
      }
      let prepared = crate::utils::model_image::prepare_file(std::path::Path::new(&resource.path))
        .await
        .map_err(ApplicationError::invalid)?;
      let directory = resource_dir.to_path_buf();
      let db = management.clone();
      let owner_id = owner.to_owned();
      let image_block = crate::utils::blocking::io(move || {
        resources::save_input_bytes(&db, &owner_id, &directory, &prepared.bytes)?;
        Ok::<_, crate::storage::repository_error::RepositoryError>(ContentBlock::ImageRef {
          mime_type: prepared.mime.into(),
          resource_id: resources::resource_id(&prepared.bytes),
          byte_count: prepared.bytes.len(),
          dimensions: Some(prepared.output_dimensions),
        })
      })
      .await
      .map_err(ApplicationError::internal)??;
      blocks.push(image_block);
    }
    return Ok(blocks);
  }

  let header = if reference.source == "webpage" {
    let name = reference.file_name.as_deref().unwrap_or(&reference.label);
    match file_spec {
      Some(spec) => format!("[Webpage reference: {}; {spec}]", json!(name)),
      None => format!("[Webpage reference: {}]", json!(name)),
    }
  } else if let Some(spec) = file_spec {
    let name = reference.file_name.as_deref().unwrap_or(&reference.label);
    let lines = match (reference.line_start, reference.line_end) {
      (Some(s), Some(e)) => format!("; lines={s}:{e}"),
      _ => String::new(),
    };
    let range = match (reference.start, reference.end) {
      (Some(s), Some(e)) => format!("; source range {s}:{e}"),
      _ => String::new(),
    };
    format!("[Reference: {}; {spec}{lines}{range}]", json!(name))
  } else {
    let seq = reference.seq.map(|n| n.to_string()).unwrap_or_default();
    let block = reference.block.map(|n| n.to_string()).unwrap_or_default();
    let range = match (reference.start, reference.end) {
      (Some(s), Some(e)) => format!(", source range {s}:{e}"),
      _ => String::new(),
    };
    format!("[Reply to message {seq}, text block {block}{range}]")
  };
  let quoted =
    reference.text.split('\n').map(|line| format!("> {line}")).collect::<Vec<_>>().join("\n");
  Ok(vec![ContentBlock::Text { text: format!("{header}\n{quoted}\n") }])
}

fn validate_limits(
  text: &str,
  metadata_len: usize,
  attachment_count: usize,
) -> Result<(), ApplicationError> {
  if text.len() > 2 * 1024 * 1024 || metadata_len > 64 * 1024 || attachment_count > 32 {
    return Err(ApplicationError::invalid(
      "input exceeds limits: text 2 MiB, metadata 64 KiB, attachments 32",
    ));
  }
  Ok(())
}

/// The message an input makes, its attachments read from the session's resources.
pub(super) async fn message(
  management: &Arc<ManagementStore>,
  owner: &str,
  resource_dir: &Path,
  mut input: Input,
  policy: Option<&super::model_media::Policy>,
) -> Result<Message, ApplicationError> {
  validate_limits(&input.text, input.metadata.to_string().len(), input.attachments.len())?;
  validate_references(owner, &input.references)?;
  let parts = ordered_parts(&input)?;
  let mut expanded_bytes = 0usize;
  let mut attachments = Vec::new();
  let mut native = std::collections::HashMap::new();
  let mut automatic = std::collections::HashMap::new();
  for attachment in &mut input.attachments {
    if !is_resource_id(&attachment.id) {
      return Err(ApplicationError::invalid("invalid attachment id"));
    }
    let resource =
      resources::read_description(management, owner, resource_dir, &attachment.id).await?;
    let uses = parts
      .iter()
      .filter(|part| matches!(part, Part::Attachment { index } if *index == attachments.len()))
      .count();
    // Files stay references unless native input was explicitly requested.
    // Count one retained copy even when a removed editor token no longer references the image.
    if attachment.kind == "image" {
      expanded_bytes =
        expanded_bytes.saturating_add(resource.byte_count.saturating_mul(uses.max(1)));
      if expanded_bytes > 128 * 1024 * 1024 {
        return Err(ApplicationError::invalid("expanded input images exceed 128 MiB"));
      }
    }
    if attachment.perceive {
      if attachment.kind != "file" || uses == 0 || resource.path.is_empty() {
        return Err(ApplicationError::invalid("native input requires a referenced local file"));
      }
      if native.len() >= 8 {
        return Err(ApplicationError::invalid("too many native attachments"));
      }
      let policy =
        policy.ok_or_else(|| ApplicationError::invalid("select a model for native media"))?;
      let sel = crate::tool::perceive::Selection::whole(std::path::PathBuf::from(&resource.path));
      let prepared =
        super::model_media::prepare(&sel, policy).await.map_err(ApplicationError::invalid)?;
      let (block, _) = prepared
        .store(management, owner, resource_dir, policy)
        .await
        .map_err(ApplicationError::invalid)?;
      native.insert(attachments.len(), block);
    } else if attachment.auto_perceive
      && attachment.kind == "file"
      && uses > 0
      && !resource.path.is_empty()
      && automatic.len() < 8
      && let Some(policy) = policy
      && policy.may_prepare(&resource.mime_type)
    {
      // Defer expensive preparation until required media have claimed their budget.
      automatic.insert(
        attachments.len(),
        crate::tool::perceive::Selection::whole(resource.path.clone().into()),
      );
    }
    attachment.byte_count = Some(resource.byte_count);
    let block = match attachment.kind.as_str() {
      "image" => {
        if !resource.mime_type.starts_with("image/") {
          return Err(ApplicationError::invalid(
            "attachment is not a supported image; supported formats: PNG, JPEG, GIF, WebP, BMP, TIFF; convert HEIF/HEIC and AVIF with a compatible decoder first",
          ));
        }
        let prepared =
          crate::utils::model_image::prepare_file(std::path::Path::new(&resource.path))
            .await
            .map_err(ApplicationError::invalid)?;
        attachment.dimensions = Some(prepared.dimensions);
        let directory = resource_dir.to_path_buf();
        let db = management.clone();
        let owner_id = owner.to_owned();
        crate::utils::blocking::io(move || {
          resources::save_input_bytes(&db, &owner_id, &directory, &prepared.bytes)?;
          Ok::<_, crate::storage::repository_error::RepositoryError>(ContentBlock::ImageRef {
            mime_type: prepared.mime.into(),
            resource_id: resources::resource_id(&prepared.bytes),
            byte_count: prepared.bytes.len(),
            dimensions: Some(prepared.output_dimensions),
          })
        })
        .await
        .map_err(ApplicationError::internal)??
      }
      "file" => {
        let directory = resource_dir.to_path_buf();
        let id = attachment.id.clone();
        if resource.mime_type == resources::WEBSITE_MIME {
          let alias = super::error::blocking(move || {
            let aliases = super::env_aliases::Aliases::open(&directory)?;
            aliases.resource(&id)
          })
          .await?;
          let url = resource.url.as_deref().unwrap_or("");
          ContentBlock::Text {
            text: format!(
              "[Website {alias}] Attached website {}: {}",
              json!(attachment.name),
              json!(url)
            ),
          }
        } else {
          let path = resource.path.clone();
          let (alias, path) = super::error::blocking(move || {
            let aliases = super::env_aliases::Aliases::open(&directory)?;
            Ok((aliases.resource(&id)?, aliases.shorten(&path)))
          })
          .await?;
          ContentBlock::Text {
            text: format!(
              "[File {alias}] Attached file {}: {}",
              json!(attachment.name),
              json!(path)
            ),
          }
        }
      }
      _ => return Err(ApplicationError::invalid("attachment kind must be image or file")),
    };
    attachments.push(block);
  }
  let mut rendered_references = Vec::with_capacity(input.references.len());
  for (index, reference) in input.references.iter().enumerate() {
    let uses = parts
      .iter()
      .filter(|part| matches!(part, Part::Reference { index: i } if *i == index))
      .count();
    rendered_references.push(
      render_reference(management, owner, resource_dir, reference, uses, &mut expanded_bytes)
        .await?,
    );
  }
  // Preserve image and explicit native input semantics. Optional media are
  // admitted in message order, never by retrying or re-enqueuing a user input.
  let mut budget = super::model_media::Budget::default();
  let mut remaining = super::model_media::Budget::bytes();
  if let Some(policy) = policy
    && (!native.is_empty() || !automatic.is_empty())
  {
    for part in &parts {
      let blocks = match part {
        Part::Text { .. } => continue,
        Part::Reference { index } => rendered_references[*index].as_slice(),
        Part::Attachment { index } => {
          if let Some(block) = native.get(index) {
            budget.reserve(policy, block, &mut remaining).map_err(ApplicationError::invalid)?;
          }
          std::slice::from_ref(&attachments[*index])
        }
      };
      for block in blocks {
        if let ContentBlock::ImageRef { byte_count, .. } = block {
          let wire = byte_count.div_ceil(3) * 4;
          if wire > remaining && !native.is_empty() {
            return Err(ApplicationError::invalid("combined media limit exceeded"));
          }
          remaining = remaining.saturating_sub(wire);
        }
      }
    }
  }
  let mut content = Vec::new();
  for part in &parts {
    match part {
      Part::Text { text } => content.push(ContentBlock::Text { text: text.clone() }),
      Part::Attachment { index } => {
        content.push(attachments[*index].clone());
        if let Some(block) = native.get(index) {
          content.push(block.clone());
        } else if remaining > 0
          && let Some(selection) = automatic.remove(index)
          && let Some(policy) = policy
          && let Ok(prepared) = super::model_media::prepare(&selection, policy).await
          && let Ok((block, _)) = prepared.store(management, owner, resource_dir, policy).await
          && budget.reserve(policy, &block, &mut remaining).is_ok()
        {
          content.push(block);
        }
      }
      Part::Reference { index } => content.extend(rendered_references[*index].iter().cloned()),
    }
  }
  if content.is_empty() {
    return Err(ApplicationError::invalid("message is empty"));
  }
  let mut metadata = json!({"custom":input.metadata,"attachments":input.attachments,"input_text":input.text,"input_parts":parts});
  if !input.references.is_empty() {
    let sources: serde_json::Map<String, Value> =
      input.references.iter().map(|r| (r.source.clone(), json!(true))).collect();
    metadata["references"] = json!(input.references);
    metadata["reference_sources"] = Value::Object(sources);
  }
  if let Some(id) = input.request_id {
    metadata["input_request_id"] = json!(id);
  }
  let db = management.clone();
  let owner_id = owner.to_owned();
  let library_metadata = metadata.clone();
  super::error::blocking(move || {
    Ok(resources::library::record_input(
      &db,
      &owner_id,
      super::library::attachments(&library_metadata),
    )?)
  })
  .await?;
  let mut message = Message::User { content, metadata };
  super::model_images::retain_input(management, owner, resource_dir, &mut message).await?;
  Ok(message)
}

/// The first input travels with session creation, so rejected uploads cannot leave empty sessions.
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct InitialInput {
  pub request_id: String,
  pub text: String,
  #[serde(default)]
  pub attachments: Vec<InitialAttachment>,
}
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct InitialAttachment {
  pub kind: String,
  #[serde(default, skip_serializing_if = "std::ops::Not::not")]
  pub perceive: bool,
  /// Best effort only. Existing explicit perception stays strict; omission stays reference-only.
  #[serde(default, skip_serializing_if = "std::ops::Not::not")]
  pub auto_perceive: bool,
  pub name: Option<String>,
  pub placeholder: Option<String>,
  pub data_base64: Option<String>,
  pub id: Option<String>,
}
impl InitialInput {
  pub(super) async fn prepare(
    self,
    management: &Arc<ManagementStore>,
    owner: &str,
    directory: &Path,
    policy: &super::model_media::Policy,
  ) -> Result<Message, ApplicationError> {
    validate_limits(&self.text, 0, self.attachments.len())?;
    // Validate the entire batch before making any bytes visible. Keep at most
    // one decoded attachment in memory; stage successful ones in temporary files.
    enum Source {
      Existing(resources::Resource),
      Pending(resources::StagedUpload),
    }
    let mut pending = Vec::new();
    for mut item in self.attachments {
      if !matches!(item.kind.as_str(), "image" | "file") {
        return Err(ApplicationError::invalid("attachment kind must be image or file"));
      }
      let staged = match (&item.id, item.data_base64.take()) {
        (Some(id), None) if is_resource_id(id) => {
          Source::Existing(resources::read_description(management, owner, directory, id).await?)
        }
        (None, Some(data)) => {
          let bytes = base64::engine::general_purpose::STANDARD
            .decode(data)
            .map_err(|_| ApplicationError::invalid("attachment data is not valid base64"))?;
          Source::Pending(
            resources::stage_upload(
              directory,
              futures_util::stream::once(async { Ok::<_, std::io::Error>(bytes) }),
              resources::MAX_UPLOAD_BYTES,
            )
            .await?,
          )
        }
        _ => {
          return Err(ApplicationError::invalid(
            "attachment requires exactly one valid id or data_base64",
          ));
        }
      };
      pending.push((item, staged));
    }
    let mut attachments = Vec::new();
    for (item, staged) in pending {
      let resource = match staged {
        Source::Existing(resource) => resource,
        Source::Pending(upload) => upload.publish(management, owner).await?,
      };
      attachments.push(Attachment {
        id: resource.id,
        kind: item.kind,
        perceive: item.perceive,
        auto_perceive: item.auto_perceive,
        name: item.name,
        placeholder: item.placeholder,
        byte_count: Some(resource.byte_count),
        dimensions: None,
      });
    }
    message(
      management,
      owner,
      directory,
      Input {
        request_id: Some(self.request_id),
        mode: InputMode::Steer,
        text: self.text,
        attachments,
        references: Vec::new(),
        metadata: Value::Null,
      },
      Some(policy),
    )
    .await
  }
}
