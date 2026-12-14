//! Correlation for session-scoped application input. A display name, an input
//! string, or a request UUID alone never proves that an application submitted it.
use super::{error::ApplicationError, input::Input};
use crate::{
  protocol::Message,
  session::{Entry, InputMode, SessionError, SessionSender},
};
use serde_json::json;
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
  pub(super) fn prepare(&self, input: &mut Input) -> Result<String, ApplicationError> {
    let mode = input.mode.get_or_insert(InputMode::Queue);
    if (mode.is_steer() && !self.steer)
      || input.request_id.is_none()
      || !input.attachments.is_empty()
      || !input.references.is_empty()
    {
      return Err(ApplicationError::invalid(
        "application inputs require permitted text mode and a UUID request_id",
      ));
    }
    // Fingerprint the normalized payload before adding the human-readable label.
    // Renaming the grant must not break retries; changing the credential must.
    let mut hash = Sha256::new().chain_update(self.scope.as_bytes());
    serde_json::to_writer(crate::utils::DigestWriter(&mut hash), input)
      .map_err(ApplicationError::internal)?;
    input.metadata =
      json!({"origin":{"type":"application","name":self.name},"data":input.metadata});
    Ok(hex::encode(hash.finalize()))
  }
  pub(super) fn mark(&self, message: &mut Message, digest: &str) {
    // The marker is outside the untrusted metadata.custom object. Check it
    // against the atomic Core receipt *and entry ID* before granting a binding.
    if let Message::User { metadata, .. } = message {
      metadata["application_receipt"] = json!({"scope":self.scope,"digest":digest});
    }
  }
}

/// Legacy receipts remain idempotent on an exact retry. Never promote a legacy
/// name-only record to an authenticated live association after token rotation.
pub(super) fn lookup(
  sender: &SessionSender,
  request: Uuid,
  digest: String,
  legacy: Option<String>,
) -> Result<Option<crate::session::EntryId>, SessionError> {
  match sender.input_receipt(request, digest) {
    Err(SessionError::InputRequestConflict) => match legacy {
      Some(legacy) => sender.input_receipt(request, legacy),
      None => Err(SessionError::InputRequestConflict),
    },
    other => other,
  }
}

pub(super) fn verified(sender: &SessionSender, entry: &Entry) -> Option<(String, Uuid)> {
  let Message::User { metadata, .. } = &entry.message else { return None };
  let marker = metadata.get("application_receipt")?;
  let scope = marker["scope"].as_str()?;
  let digest = marker["digest"].as_str()?;
  if scope.len() != 64 || digest.len() != 64 {
    return None;
  }
  let id = metadata["input_request_id"].as_str()?.parse().ok()?;
  (sender.input_receipt(id, digest.to_owned()).ok()?? == entry.id).then(|| (scope.to_owned(), id))
}
