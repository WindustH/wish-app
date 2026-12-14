//! The same input reading as the session gauge. Never count remotely for a reminder.
use super::{ContentBlock, Message, TokenEstimator, json};
use crate::{
  application::{provider::Provider, session::status::latest_context_call},
  protocol::Request,
  session::{GenerationId, SessionReader},
};
use std::sync::{Arc, Mutex};

#[derive(serde::Serialize)]
#[serde(rename_all = "camelCase")]
pub(in crate::application) struct Budget {
  window_tokens: Option<u64>,
  trigger_tokens: Option<u64>,
  last_input_tokens: Option<u64>,
  #[serde(skip)]
  estimator: TokenEstimator,
}
impl Budget {
  pub(in crate::application) fn read(
    reader: &SessionReader,
    provider: &Provider,
    model: &str,
    generation: GenerationId,
  ) -> Option<Self> {
    let active = reader.get_generation(generation).ok()?;
    let compaction = active.config.compaction.as_ref();
    let trigger_tokens = compaction.map(|c| c.trigger_tokens);
    let estimator = compaction.map(|c| c.estimator).unwrap_or_default();
    let window_tokens = provider.config.models.get(model).and_then(|m| {
      ["context_window_tokens", "context_window"]
        .into_iter()
        .find_map(|key| m[key].as_u64().filter(|&v| v > 0))
    });
    let last_input_tokens = latest_context_call(&reader.get_model_calls(), generation, model)
      .and_then(|c| c.last_request_input_tokens);
    Some(Self { window_tokens, trigger_tokens, last_input_tokens, estimator })
  }
  fn limit(&self) -> Option<u64> {
    self.trigger_tokens.into_iter().chain(self.window_tokens).min()
  }
}

/// Once per band in an open session, independently of the lifetime of a model wrapper.
#[derive(Clone, Default)]
pub(in crate::application) struct Reminders(Arc<Mutex<Option<Sent>>>);
#[derive(PartialEq, Eq)]
struct Scope {
  provider: String,
  model: String,
  generation: GenerationId,
  trigger: Option<u64>,
  window: Option<u64>,
}
struct Sent {
  scope: Scope,
  band: u64,
}
pub(in crate::application) struct Reminder {
  pub message: Message,
  sent: Sent,
  reminders: Reminders,
}
impl Reminder {
  pub(in crate::application) fn accepted(self) {
    *self.reminders.0.lock().unwrap() = Some(self.sent);
  }
}
impl Reminders {
  pub(in crate::application) async fn prepare(
    &self,
    reader: &SessionReader,
    provider: &Arc<Provider>,
    request: &Request,
    generation: GenerationId,
  ) -> Option<Reminder> {
    if !request.tools.iter().any(|tool| tool.name == "context") {
      return None;
    }
    let reader = reader.clone();
    let owner = provider.clone();
    let model = request.model.clone();
    let budget =
      crate::utils::blocking::io(move || Budget::read(&reader, &owner, &model, generation))
        .await
        .ok()??;
    let limit = budget.limit()?;
    let scope = Scope {
      provider: provider.id.clone(),
      model: request.model.clone(),
      generation,
      trigger: budget.trigger_tokens,
      window: budget.window_tokens,
    };
    let last = self.0.lock().unwrap().as_ref().filter(|s| s.scope == scope).map_or(0, |s| s.band);
    // Match the UI's high-water line, with one final nudge close to the limit.
    if last == 95 {
      return None;
    }
    let (used, source) = match budget.last_input_tokens {
      Some(tokens) => (tokens, "last provider-reported input"),
      None => (budget.estimator.estimate_request(request), "estimated current input"),
    };
    let band = [95u64, 85]
      .into_iter()
      .find(|&b| u128::from(used) * 100 >= u128::from(limit) * u128::from(b))?;
    if band <= last {
      return None;
    }
    let window = budget.window_tokens.map_or_else(|| "unknown".into(), |n| n.to_string());
    let trigger = budget.trigger_tokens.map_or_else(|| "off".into(), |n| n.to_string());
    let remaining = limit.saturating_sub(used);
    let text = format!(
      "[Context budget at this turn, in tokens: {source} {used}; model window {window}; automatic compaction trigger {trigger}; remaining to the earlier limit {remaining}. Consider using the `context` tool to inspect and trim obsolete material if helpful. Preserve the user's task and constraints.]"
    );
    Some(Reminder {
      message: Message::Developer {
        fixed: Some(false),
        metadata: json!({"source":"wish_context_budget"}),
        content: vec![ContentBlock::Text { text }],
      },
      reminders: self.clone(),
      sent: Sent { scope, band },
    })
  }
}
