//! Materialize native media while the tool's publication lease protects the source.
use super::{ResourcePublication, SessionTools};
use crate::{
  application::{
    error::{ApplicationError, blocking},
    session::SessionSlot,
  },
  executor::ExecutionControl,
  protocol::ContentBlock,
  session::{ToolCall, ToolOutcome},
  storage::resources,
  tool::perceive,
};
use serde_json::json;
use std::sync::Arc;

impl SessionTools {
  pub(super) async fn perceive(
    &self,
    call: &ToolCall,
    control: &ExecutionControl,
    publication: Option<ResourcePublication>,
  ) -> ToolOutcome {
    let mut call = call.clone();
    if let Some(slot) = self.slot.upgrade()
      && slot.get_descriptor().tools.shell
      && let Some(path) = call.arguments["path"].as_str()
    {
      match slot.aliases.expand(path) {
        Ok(path) => {
          let id = std::path::Path::new(&path)
            .strip_prefix(&slot.resource_dir)
            .ok()
            .and_then(|p| p.to_str())
            .filter(|id| resources::is_resource_id(id));
          if let Some(id) = id {
            let owner = slot.get_descriptor().id;
            match resources::read_description(&slot.management, &owner, &slot.resource_dir, id)
              .await
            {
              Ok(resource) if !resource.path.is_empty() => {
                call.arguments["path"] = json!(resource.path)
              }
              _ => call.arguments["path"] = json!(path),
            }
          } else {
            call.arguments["path"] = json!(path);
          }
        }
        Err(error) => return ToolOutcome::Failed(error.to_string()),
      }
    }
    let Some(slot) = self.slot.upgrade() else {
      return ToolOutcome::Failed("the session is closed".into());
    };
    let work = async {
      let mut sel = perceive::Selection::parse(&call)?;
      let original_path = sel.path.clone();
      let _snapshot;
      if !slot.get_descriptor().tools.shell {
        _snapshot =
          crate::application::script::snapshot(slot.clone(), &sel.path.to_string_lossy()).await?;
        sel.path = _snapshot.path().to_owned();
      }
      let header = crate::application::model_media::signature(&sel.path).await?;
      if crate::utils::image_format::supported_mime(&header).is_some()
        || crate::utils::image_format::unsupported_format(&header) != "unknown or corrupt data"
      {
        // A still image (or the first animation frame) has no selectable pages or clip.
        // Provider-filled selectors must not prevent or change its normal decoding.
        let image = crate::utils::model_image::prepare_file(&sel.path).await?;
        let original = tokio::fs::metadata(&sel.path).await.map_err(|e| e.to_string())?.len();
        let output = json!({"kind":"image","path":original_path,"mime_type":image.mime,"byte_count":image.bytes.len(),"original_byte_count":original,"model_image_max_edge":2048});
        return Ok(Self::store_image(slot, publication, image, output).await);
      }
      let app = slot.app.upgrade().ok_or("server is closed")?;
      let desc = slot.get_descriptor();
      let provider = app.get_provider(&desc.provider).map_err(|e| e.to_string())?;
      let model = slot.status.lock().unwrap().config.model.clone();
      let policy = crate::application::model_media::Policy::new(&provider, &model).for_perception();
      let prepared = crate::application::model_media::prepare(&sel, &policy).await?;
      let (block, mut output) =
        prepared.store(&slot.management, &desc.id, &slot.resource_dir, &policy).await?;
      output["path"] = json!(original_path);
      drop(publication);
      Ok::<_, String>(ToolOutcome::SuccessWithInput {
        output,
        input: vec![block],
        model_text: Some(
          "Prepared native input; check the following content for delivery or omission.".into(),
        ),
      })
    };
    match control.run_until_cancelled(Box::pin(work)).await {
      Some(Ok(outcome)) => outcome,
      Some(Err(e)) => ToolOutcome::Failed(format!("perceive: {e}")),
      None => ToolOutcome::Cancelled,
    }
  }
  async fn store_image(
    slot: Arc<SessionSlot>,
    publication: Option<ResourcePublication>,
    image: Arc<crate::utils::model_image::Prepared>,
    mut output: serde_json::Value,
  ) -> ToolOutcome {
    let owner_id = slot.get_descriptor().id;
    let saved = blocking(move || {
      let _publication = publication;
      let path =
        resources::save_input_bytes(&slot.management, &owner_id, &slot.resource_dir, &image.bytes)
          .map_err(ApplicationError::internal)?;
      let resource_id = path.file_name().unwrap().to_string_lossy().into_owned();
      slot.aliases.resource(&resource_id)?;
      Ok((
        path,
        ContentBlock::ImageRef {
          mime_type: image.mime.into(),
          resource_id,
          byte_count: image.bytes.len(),
          dimensions: Some(image.output_dimensions),
        },
      ))
    })
    .await;
    match saved {
      Ok((path, block)) => {
        output["session_path"] = json!(path);
        ToolOutcome::SuccessWithInput {
          output,
          input: vec![block],
          model_text: Some(String::new()),
        }
      }
      Err(error) => ToolOutcome::Failed(error.to_string()),
    }
  }
}
