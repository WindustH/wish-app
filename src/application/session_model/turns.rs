//! One volatile checkpoint per open session. Match the effective projected inputs,
//! including image admission, before materializing bytes for the new wire suffix.
use super::*;
use crate::client::turn::TurnAttempt;
use crate::protocol::{
  endpoint::Credentials, model_use::incremental::IncrementalProtocol as Protocol,
};
use sha2::{Digest, Sha256};
use std::sync::Weak;

#[derive(Clone, Default)]
pub(in crate::application) struct TurnHistory(Arc<Mutex<Option<Checkpoint>>>);
struct Checkpoint {
  pending: Pending,
  id: String,
}
pub(super) struct Pending {
  provider: Weak<Provider>,
  credentials: Credentials,
  slot: usize,
  generation: usize,
  controls: [u8; 32],
  messages: Vec<[u8; 32]>,
  model: String,
  attempt: TurnAttempt,
}
fn digest(value: &impl serde::Serialize) -> [u8; 32] {
  let mut hash = Sha256::new();
  serde_json::to_writer(crate::utils::DigestWriter(&mut hash), value)
    .expect("protocol values serialize");
  hash.finalize().into()
}
impl Pending {
  pub(super) fn commit(
    mut self,
    messages: &[Message],
    history: TurnHistory,
  ) -> Option<Box<dyn FnOnce() + Send>> {
    let id = self.attempt.returned.lock().unwrap().take()?;
    for message in messages {
      if let Message::Reasoning { .. } = message {
        let mut message = message.clone();
        if let Message::Reasoning { source_model, .. } = &mut message {
          *source_model = Some(self.model.clone());
        }
        self.messages.push(digest(&message));
      } else {
        self.messages.push(digest(message));
      }
    }
    self.attempt.previous = None;
    Some(Box::new(move || {
      *history.0.lock().unwrap() = Some(Checkpoint { pending: self, id });
    }))
  }
}
fn declined_upgrade(error: &Error) -> bool {
  matches!(error, Error::Upstream {
    status: None | Some(200..=400 | 403 | 404 | 405 | 426 | 429 | 500..=599),
    code: Some(code), ..
  } if code == "websocket_handshake")
}

impl SessionModel {
  pub(in crate::application) fn extend_turn(&self, prior_len: usize, next: &Request) {
    let mut slot = self.pending.lock().unwrap();
    let Some(pending) = slot.as_mut() else { return };
    // Never re-use a parent cursor for its successor. Preserve previously
    // projected media hashes and extend only for a simple text handoff.
    let Some(added) = next.conversation.get(prior_len..) else {
      slot.take();
      return;
    };
    if pending.messages.len() != prior_len
      || !matches!(added.last(), Some(Message::User { .. }))
      || added.iter().any(|m| {
        !matches!(m, Message::User { .. } | Message::Assistant { .. } | Message::Reasoning { .. })
      })
    {
      slot.take();
      return;
    }
    pending.messages.extend(added.iter().map(digest));
  }
  pub(in crate::application) fn turn_protocol(&self, request: &Request) -> Option<Protocol> {
    let cfg = &self.provider.config;
    if request.stream
      && cfg.incremental.is_none()
      && cfg.protocol == "openai_responses"
      && crate::client::steering::supports_model(&request.model)
      && matches!(
        (cfg.base_url.trim_end_matches('/'), cfg.path.as_str()),
        ("https://api.openai.com/v1", "/responses") | ("https://api.openai.com", "/v1/responses")
      )
    {
      return Some(Protocol::ResponsesWebsocket);
    }
    self.incremental_protocol(request.stream)
  }
  pub(in crate::application) fn incremental_protocol(&self, stream: bool) -> Option<Protocol> {
    let config = &self.provider.config;
    let protocol = config.incremental.or_else(|| {
      (config.protocol == "codex_responses"
        && config.base_url.trim_end_matches('/') == "https://chatgpt.com/backend-api/codex")
        .then_some(Protocol::ResponsesWebsocket)
    });
    protocol.filter(|p| *p != Protocol::Disabled && (*p != Protocol::ResponsesWebsocket || stream))
  }
  pub(super) async fn continue_turn(
    &self,
    original: &Request,
    generation: usize,
    slot: usize,
    mut client: ModelClient,
    notice: Option<&Message>,
  ) -> Result<CallResponse<<Self as ModelCaller>::Stream>, Error> {
    self.pending.lock().unwrap().take();
    let Some(protocol) = self.turn_protocol(original) else {
      client.turn = None;
      return self.call_full(original, &client, notice).await;
    };
    let (mut logical, _, deliveries) =
      self.prepare_projection(original, InputProjection::Inspect).await?;
    // A local omission notice is appended after the input for this turn only.
    if deliveries.iter().any(|d| d.reason.is_some()) {
      self.history.0.lock().unwrap().take();
      client.turn = None;
      return self.call_full(original, &client, notice).await;
    }
    let messages = std::mem::take(&mut logical.conversation);
    let controls = digest(&logical);
    let hashes: Vec<_> = messages.iter().map(digest).collect();
    let previous = self.history.0.lock().unwrap().take().filter(|c| {
      let p = &c.pending;
      p.provider.ptr_eq(&Arc::downgrade(&self.provider))
        && p.slot == slot
        && &p.credentials == client.get_credentials()
        && p.generation == generation
        && p.controls == controls
        && p.attempt.protocol == protocol
        && p.messages.len() < hashes.len()
        && hashes.starts_with(&p.messages)
        && messages[p.messages.len()..].iter().all(|m| {
          matches!(
            m,
            Message::User { .. }
              | Message::Developer { .. }
              | Message::System { .. }
              | Message::ToolResult { .. }
          )
        })
    });
    drop(messages);
    let mut attempt = TurnAttempt {
      protocol,
      previous: previous.as_ref().map(|c| (c.id.clone(), c.pending.messages.len())),
      conversation: Default::default(),
      returned: Default::default(),
      socket: (protocol == Protocol::ResponsesWebsocket).then(|| {
        previous
          .as_ref()
          .and_then(|c| c.pending.attempt.socket.clone())
          .unwrap_or_else(|| client.responses_socket())
      }),
    };
    drop(previous);
    loop {
      let projection = attempt
        .previous
        .as_ref()
        .map_or(InputProjection::Send, |(_, n)| InputProjection::SendSuffix(*n));
      let (mut request, included, deliveries) =
        self.prepare_projection(original, projection).await?;
      // A snapshot advisory goes only on the wire. A successful cursor already
      // contains it; local prefix hashes and suffix offsets count stored messages.
      request.conversation.extend(notice.cloned());
      if let Some(observer) = &self.instruction_observer {
        observer.record_images(deliveries).await?;
      }
      self.record_instructions(original, &request).await?;
      client.turn = Some(attempt.clone());
      match client.call(&request).await {
        Ok(response) => {
          *self.pending.lock().unwrap() = Some(Pending {
            provider: Arc::downgrade(&self.provider),
            slot,
            credentials: client.get_credentials().clone(),
            generation,
            controls,
            messages: hashes,
            model: request.model,
            attempt,
          });
          return Ok(response);
        }
        Err(Error::Upstream { status: Some(400 | 422), ref code, .. })
          if protocol == Protocol::AnthropicThreads
            && code.as_deref() == Some("thread_unsupported_request") =>
        {
          client.turn = None;
          return self.call_full(original, &client, notice).await;
        }
        Err(err) if attempt.previous.is_some() && protocol.stale(&err) => {
          attempt.previous = None;
          attempt.conversation = Default::default();
          attempt.returned = Default::default();
          if attempt.socket.is_some() {
            attempt.socket = Some(client.responses_socket());
          }
        }
        Err(e) if self.provider.accounts.len() > 1 && e.account_failure().is_some() => {
          return Err(self.with_model_context(e, &request.model));
        }
        // A proxy can serve an ordinary HTTP page or forbid upgrades while
        // accepting POST. No model generation has started at the handshake.
        Err(error) if declined_upgrade(&error) => {
          // HTTP fallback still reaches the same upstream. A declined upgrade
          // with a wait instruction is not permission to send immediately.
          if let Some(ms) = error.get_retry_after_ms() {
            if !crate::utils::retry::WaitBudget::default().admit(ms) {
              return Err(self.with_model_context(error, &request.model));
            }
            tokio::time::sleep(std::time::Duration::from_millis(ms)).await;
          }
          client.turn = None;
          return self.call_full(original, &client, notice).await;
        }
        Err(error) if self.record_rejection(&error, &request.model, included) => {
          client.turn = None;
          return self.call_full(original, &client, notice).await;
        }
        Err(error) => return Err(self.with_model_context(error, &request.model)),
      }
    }
  }
}
