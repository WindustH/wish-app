//! Application grants submit typed text input, never a subset of the operator's
//! attachment/editor schema. The two sources meet only at durable admission.
use super::{error::ApplicationError, input::Input};
use crate::{
  protocol::Message,
  session::{Entry, InputMode, SessionSender},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use uuid::Uuid;

#[derive(Clone)]
pub(crate) struct Caller {
  name: String,
  pub(super) scope: String,
  pub(super) steer: bool,
}
impl Caller {
  pub(crate) fn new(name: String, session: Uuid, bearer: &str, steer: bool) -> Self {
    // Neither the bearer nor its reusable grant-file digest enters session storage.
    let scope = hex::encode(
      Sha256::new()
        .chain_update(b"wish/application-input/v1\0")
        .chain_update(session.as_bytes())
        .chain_update(bearer.as_bytes())
        .finalize(),
    );
    Self { name, scope, steer }
  }
}
fn queue() -> InputMode {
  InputMode::Queue
}
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ApplicationInput {
  request_id: Uuid,
  #[serde(default = "queue")]
  mode: InputMode,
  text: String,
  #[serde(default)]
  metadata: Value,
}

/// The HTTP adapter constructs the variant from verified authority, not body fields.
pub(crate) enum Submission {
  Operator(Input),
  Application(Caller, ApplicationInput),
}
pub(super) struct Prepared {
  pub input: Input,
  pub receipt: Option<(Uuid, String)>,
  pub binding: Option<Binding>,
}
impl Submission {
  pub(super) fn prepare(self) -> Result<Prepared, ApplicationError> {
    match self {
      Self::Operator(input) => {
        let receipt = if let Some(raw) = &input.request_id {
          let id = Uuid::parse_str(raw)
            .map_err(|_| ApplicationError::invalid("request_id must be a UUID"))?;
          let digest = crate::storage::resources::resource_id(
            &serde_json::to_vec(&input).map_err(ApplicationError::internal)?,
          );
          Some((id, digest))
        } else {
          None
        };
        Ok(Prepared { input, receipt, binding: None })
      }
      Self::Application(caller, body) => {
        if body.mode == InputMode::Immediate {
          return Err(ApplicationError::invalid("immediate delivery requires an operator"));
        }
        if body.mode.is_steer() && !caller.steer {
          return Err(ApplicationError::invalid("application lacks steer permission"));
        }
        // A label change must not break retries. A credential change must not
        // transfer ownership of a request, even with an identical body and name.
        let mut hash = Sha256::new().chain_update(caller.scope.as_bytes());
        serde_json::to_writer(crate::utils::DigestWriter(&mut hash), &body)
          .map_err(ApplicationError::internal)?;
        let digest = hex::encode(hash.finalize());
        let input = Input {
          text: body.text,
          request_id: Some(body.request_id.to_string()),
          mode: body.mode,
          attachments: Vec::new(),
          references: Vec::new(),
          metadata: json!({"origin":{"type":"application","name":caller.name},"data":body.metadata}),
        };
        Ok(Prepared {
          input,
          receipt: Some((body.request_id, digest.clone())),
          binding: Some(Binding { scope: caller.scope, digest }),
        })
      }
    }
  }
}
#[derive(Serialize, Deserialize)]
pub(super) struct Binding {
  scope: String,
  digest: String,
}
impl Binding {
  pub(super) fn mark(self, message: &mut Message) {
    if let Message::User { metadata, .. } = message {
      metadata["application_receipt"] = json!(self);
    }
  }
  /// Client metadata or a copied marker cannot establish a binding. Only
  /// Core's receipt for this exact queued entry is authoritative.
  pub(super) fn verify(sender: &SessionSender, entry: &Entry) -> Option<(String, Uuid)> {
    let Message::User { metadata, .. } = &entry.message else { return None };
    let Self { scope, digest } =
      serde_json::from_value(metadata.get("application_receipt")?.clone()).ok()?;
    if scope.len() != 64 || digest.len() != 64 {
      return None;
    }
    let id = metadata["input_request_id"].as_str()?.parse().ok()?;
    (sender.input_receipt(id, digest).ok()?? == entry.id).then_some((scope, id))
  }
}
