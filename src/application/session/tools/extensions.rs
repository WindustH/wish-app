//! Permission-aware host adapter for extension discovery and independent tool invocation.
mod host;
use super::{
  Capability, ExecutionControl, Ordering, SessionTools, ToolCall, ToolDelivery, ToolOutcome,
};
use crate::extensions::catalog::{self, Permission, Registration};
use crate::tool::providers::{Catalog, Provider};
use serde::Deserialize;
use serde_json::{Value, json};
#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
enum Discovery {
  Search {
    #[serde(default)]
    tags: Vec<String>,
  },
  Inspect {
    tool: String,
  },
}
pub(super) fn specification(delivery: ToolDelivery) -> crate::protocol::Tool {
  let mut tool=crate::protocol::Tool {
    name: "extension_tools".into(),
    description: "Search by tag, inspect the schema, then call the chosen tool. Set service in its arguments for a specific provider. Never repeat an uncertain paid call.".into(),
    input_schema: json!({
      "type": "object",
      "additionalProperties": false,
      "required": ["action"],
      "properties": {
        "action": {"type": "string", "enum": ["search", "inspect"]},
        "tags": {
          "type": "array",
          "maxItems": 16,
          "items": {"type": "string", "maxLength": 64},
          "description": "Filter tags (all supplied tags must match), e.g. image, search, fetch, editing, mask."
        },
        "tool": {"type": "string"}
      }
    }),
  };
  if delivery == ToolDelivery::Tool {
    let fields = &mut tool.input_schema["properties"];
    fields["action"]["enum"] = json!(["search", "inspect", "call"]);
    fields["arguments_json"] = json!({"type":"string","description":"For call only: JSON object encoded as a string, matching the inspected tool schema."});
  }
  tool
}

// Some model endpoints accept only function names present in the advertised
// schema. Unwrap once at the model boundary, before background handoff. The
// script and shell brokers keep using their own authorized named commands.
#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
enum NamedCall {
  Call { tool: String, arguments_json: String },
}
impl SessionTools {
  pub(super) fn model_extension(&self, call: &ToolCall) -> Result<Option<ToolCall>, String> {
    if call.name != catalog::DISCOVERY_TOOL || call.arguments["action"] != "call" {
      return Ok(None);
    }
    let NamedCall::Call { tool, arguments_json } = call.parse_arguments()?;
    let slot = self.slot.upgrade().ok_or("session is closed")?;
    let registration = catalog::find(&tool).ok_or("unknown extension tool")?;
    let capability = Capability::from_permission(registration.permission);
    if !slot.get_descriptor().tools.advertised(capability) {
      return Err("extension tool is not enabled for direct calls".into());
    }
    let arguments: serde_json::Map<String, Value> = serde_json::from_str(&arguments_json)
      .map_err(|_| "arguments_json must encode a JSON object")?;
    Ok(Some(ToolCall {
      call_id: call.call_id.clone(),
      name: tool,
      arguments: Value::Object(arguments),
    }))
  }
  fn extension_enabled(&self, permission: Permission) -> bool {
    match permission {
      Permission::ImageGeneration => &self.image_generate_on,
      Permission::AudioGeneration => &self.sound_on,
      Permission::WebSearch => &self.web_search_on,
      Permission::WebFetch => &self.web_fetch_on,
    }
    .load(Ordering::Acquire)
  }
  fn available_services(&self, permission: Permission) -> Result<Catalog, String> {
    if !self.extension_enabled(permission) {
      return Err("extension is disabled for this session".into());
    }
    super::services::listing(&self.slot, Capability::from_permission(permission))
  }
  fn discover(&self, args: Discovery) -> Result<Value, String> {
    match args {
      Discovery::Search { tags } => {
        if tags.len() > 16 || tags.iter().any(|v| v.len() > 64) {
          return Err("too many or oversized tags".into());
        }
        let mut catalogs = std::collections::HashMap::new();
        let mut tools = Vec::new();
        for registration in catalog::registrations() {
          if !tags
            .iter()
            .all(|tag| registration.tags.iter().any(|known| known.eq_ignore_ascii_case(tag.trim())))
          {
            continue;
          }
          let permission = registration.permission;
          if !self.extension_enabled(permission) {
            continue;
          }
          let catalog = match catalogs.entry(permission) {
            std::collections::hash_map::Entry::Occupied(e) => e.into_mut(),
            std::collections::hash_map::Entry::Vacant(e) => {
              e.insert(self.available_services(permission)?)
            }
          };
          let services: Vec<_> =
            catalog.available().filter(|p| supports(p, registration)).map(|p| &p.id).collect();
          if !services.is_empty() {
            tools.push(
              json!({"tool":registration.name,"summary":registration.summary,"services":services}),
            );
          }
        }
        Ok(json!({"tools":tools}))
      }
      Discovery::Inspect { tool } => {
        let registration = catalog::find(&tool).ok_or("unknown extension tool")?;
        let catalog = self.available_services(registration.permission)?;
        let services: Vec<_> =
          catalog.available().filter(|p| supports(p, registration)).map(describe).collect();
        if services.is_empty() {
          return Err("extension tool is unavailable".into());
        }
        Ok(json!({"extension":registration.extension,"tool":registration.tool(),
          "examples":(registration.examples)(),"services":services}))
      }
    }
  }
  pub(super) async fn execute_extension(
    &self,
    call: &ToolCall,
    control: &ExecutionControl,
  ) -> ToolOutcome {
    if call.name == catalog::DISCOVERY_TOOL {
      return match call.parse_arguments().and_then(|args| self.discover(args)) {
        Ok(output) => ToolOutcome::Report {
          text: output.to_string(),
          metadata: Value::Null,
          output,
          failed: false,
        },
        Err(error) => ToolOutcome::Failed(error),
      };
    }
    let Some(registration) = catalog::find(&call.name) else {
      return ToolOutcome::Failed("unknown extension tool".into());
    };
    let catalog = match self.available_services(registration.permission) {
      Ok(catalog) => catalog,
      Err(error) => return ToolOutcome::Failed(error),
    };
    let mut arguments = call.arguments.clone();
    let model = if registration.model_override {
      match arguments.as_object_mut().and_then(|args| args.remove("model")) {
        None => None,
        Some(Value::String(model)) => {
          if let Err(error) = catalog::validate_model(&model) {
            return ToolOutcome::Failed(error);
          }
          Some(model)
        }
        _ => return ToolOutcome::Failed("model must be a string".into()),
      }
    } else {
      None
    };
    let invocation = match (registration.parse)(arguments) {
      Ok(value) => value,
      Err(error) => return ToolOutcome::Failed(error),
    };
    let host = host::Adapter {
      tools: self,
      registration,
      services: catalog.available().filter(|p| supports(p, registration)).collect(),
      model: model.as_deref(),
    };
    match control.run_until_cancelled(invocation.execute(&host)).await {
      Some(Ok(report)) => ToolOutcome::Report {
        text: report.text,
        output: report.output,
        metadata: report.metadata,
        failed: false,
      },
      Some(Err(crate::extensions::invocation::Failure::Rejected(error))) => {
        ToolOutcome::Failed(error)
      }
      Some(Err(crate::extensions::invocation::Failure::Unknown(error))) => {
        ToolOutcome::Unknown(error)
      }
      None if matches!(registration.permission, Permission::WebSearch | Permission::WebFetch) => {
        ToolOutcome::Cancelled
      }
      None => ToolOutcome::Unknown(format!(
        "{} interrupted; upstream may have processed the request; do not automatically resubmit",
        registration.name
      )),
    }
  }
}

fn supports(provider: &Provider, registration: &Registration) -> bool {
  registration.service_presets.contains(&provider.preset.as_str())
}
fn describe(p: &Provider) -> Value {
  let mut capabilities = json!({
    "image_options":p.image_options, "reference_images":p.reference_images,
    "mask_editing":p.mask_editing,"markup_editing":p.markup_editing,
    "image_required":p.image_required,
  });
  if let Some(fields) = capabilities.as_object_mut() {
    fields.retain(|_, v| !v.is_null());
  }
  let mut service = json!({"id":p.id,"name":p.name,"preset":p.preset,"capabilities":capabilities});
  if let Some(model) = &p.model {
    service["model"] = json!(model);
  }
  service
}
