//! Session automation. Operator grants are separate from agent calls. Internal
//! facts contain identifiers, never prompts, command lines or tool outputs.
mod filter;
use super::{
  app::App,
  error::{ApplicationError as Error, blocking},
  session::SessionSlot,
};
use crate::{
  protocol::Tool,
  session::{Session, ToolCall, ToolOutcome},
  storage::{
    StorageError, Transaction,
    automation::{Policy, Receipt, Rule, TYPES, Work},
  },
};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{sync::Arc, time::Duration};
use tokio::sync::Semaphore;

async fn db<T: Send + 'static>(
  app: &App,
  f: impl FnOnce(&mut Transaction<'_>) -> Result<T, StorageError> + Send + 'static,
) -> Result<T, Error> {
  let storage = app.storage.clone();
  blocking(move || Ok(storage.transaction(f)?)).await
}
#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
enum Action {
  List,
  Subscribe { rule: Rule },
  Unsubscribe { id: String },
  Ack { id: i64 },
  Policy { policy: Policy },
  Emit { data: Value },
}
// Keep substantial headroom for the surrounding event, persistence and tool envelopes.
fn shallow(value: &Value, remaining: u8) -> bool {
  if remaining == 0 {
    return false;
  }
  match value {
    Value::Object(o) => o.values().all(|v| shallow(v, remaining - 1)),
    Value::Array(a) => a.iter().all(|v| shallow(v, remaining - 1)),
    _ => true,
  }
}
fn validate(r: &mut Rule, session: &str, agent: bool) -> Result<Option<String>, Error> {
  if !TYPES.contains(&r.kind.as_str())
    || !matches!(r.mode.as_str(), "inbox" | "context" | "wake" | "notify")
    || r.name.len() > 128
    || r.instruction.len() > 2048
    || r.filter.len() > 4096
    || r.equals.len() > 12
    || !r.equals.values().all(|v| shallow(v, 16))
    || serde_json::to_vec(&r.equals).map_err(Error::internal)?.len() > 1024
  {
    return Err(Error::invalid("invalid subscription fields or limits"));
  }
  if agent && r.mode == "notify" {
    return Err(Error::invalid("operator required"));
  }
  if !r.filter.is_empty() && !super::script::AVAILABLE {
    return Err(Error::invalid("filter engine not available"));
  }
  if r.kind == "timer.fired" {
    if !(1..=31_536_000).contains(&r.after)
      || r.interval > 31_536_000
      || (r.interval != 0 && r.interval < 60)
      || !r.filter.is_empty()
      || !r.equals.is_empty()
      || agent && r.interval != 0
    {
      return Err(Error::invalid(
        "timer requires after (1–31536000 seconds); no filters; operator intervals must be at least 60 seconds",
      ));
    }
    r.once = r.interval == 0;
    r.source.clear();
    return Ok(None);
  }
  if r.interval != 0 || r.after != 0 {
    return Err(Error::invalid("only timers take a schedule"));
  }
  if r.kind == "external.received" || r.kind == "session.created" {
    if agent {
      return Err(Error::invalid("operator subscription required"));
    }
    r.source.clear();
    return Ok(None);
  }
  if r.source.is_empty() {
    r.source = session.into()
  }
  if agent
    && (r.source != session
      || !matches!(
        r.kind.as_str(),
        "message.user.created"
          | "task.completed"
          | "task.failed"
          | "task.timeout"
          | "task.cancelled"
      ))
  {
    return Err(Error::invalid(
      "agents can subscribe only to their own inputs, background tasks and one-shot timers",
    ));
  }
  if r.mode == "wake" && r.source == session {
    return Err(Error::invalid(
      "self wake is not allowed; background tasks already resume their owner",
    ));
  }
  if r.source.len() > 128 {
    return Err(Error::invalid("invalid event source"));
  }
  Ok(Some(Session::build_key(&r.source)))
}
pub(crate) async fn manage(
  slot: Arc<SessionSlot>,
  args: Value,
  agent: bool,
) -> Result<Value, Error> {
  let app = slot.app.upgrade().ok_or_else(Error::shutting_down)?;
  app.lifecycle.require_open()?;
  let _update = if agent { Some(slot.update_lock.clone().lock_owned().await) } else { None };
  let _admit = slot.admit()?;
  let desc = slot.get_descriptor();
  let key = Session::build_key(&desc.id);
  if agent && !desc.tools.event {
    return Err(Error::conflict("event management disabled"));
  }
  let action: Action = serde_json::from_value(args).map_err(|e| Error::invalid(e.to_string()))?;
  if agent
    && slot.automatic_run()
    && matches!(action, Action::Emit { .. } | Action::Subscribe { .. })
  {
    return Err(Error::conflict("automatic runs cannot emit events or create subscriptions"));
  }
  let result = match action {
    Action::List => return db(&app, move |t| t.overview(&key, agent)).await,
    Action::Policy { policy } if !agent => {
      if !(1..=60).contains(&policy.hourly)
        || !(1..=500).contains(&policy.daily)
        || !(5..=86400).contains(&policy.cooldown)
      {
        return Err(Error::invalid("hourly 1–60, daily 1–500, cooldown 5–86400 seconds"));
      }
      db(&app, move |t| t.set_policy(&key, policy)).await?;
      json!({"updated":true})
    }
    Action::Subscribe { mut rule } => {
      let source = validate(&mut rule, &desc.id, agent)?;
      db(&app, move |t| t.subscribe(&key, source, rule, agent))
        .await?
        .ok_or_else(|| Error::invalid("unknown source session or subscription capacity reached"))?
    }
    Action::Unsubscribe { id } => {
      json!({"removed":db(&app,move|t|t.unsubscribe(&key,&id,agent)).await?})
    }
    Action::Ack { id } => json!({"removed":db(&app,move|t|t.ack(&key,id,agent)).await?}),
    Action::Emit { data } => {
      if !data.is_object() || !shallow(&data, 16) || data.to_string().len() > 8192 {
        return Err(Error::invalid("expected data object up to 8 KiB"));
      }
      let n = db(&app, move |t| t.emit_fact("custom.emitted", &key, || data)).await?;
      if agent { json!({"emitted":true}) } else { json!({"matched":n}) }
    }
    _ => return Err(Error::invalid("operator required")),
  };
  Ok(result)
}
pub(crate) async fn operator(app: Arc<App>, id: String, args: Value) -> Result<Value, Error> {
  manage(app.get_session(&id).await?, args, false).await
}
#[derive(Deserialize)]
pub(crate) struct External {
  specversion: String,
  id: String,
  #[serde(rename = "type")]
  kind: String,
  data: Value,
}
pub(crate) async fn receive(
  app: Arc<App>,
  id: String,
  token: String,
  input: External,
) -> Result<Value, Error> {
  if token.len() != 64 {
    return Err(Error::unauthorized());
  }
  if input.specversion != "1.0"
    || input.id.trim().is_empty()
    || input.id.chars().any(char::is_control)
    || input.kind.chars().any(char::is_control)
    || input.id.len() > 128
    || input.kind.len() > 128
    || input.kind.trim().is_empty()
    || !input.data.is_object()
    || !shallow(&input.data, 16)
    || input.data.to_string().len() > 8192
  {
    return Err(Error::invalid("expected CloudEvents 1.0 id, type, and data object up to 8 KiB"));
  }
  let mut data = input.data;
  data["external_type"] = json!(input.kind);
  let r = db(&app, move |t| t.external(&id, &token, &input.id, data)).await?;
  let status = match r {
    Receipt::Accepted => "accepted",
    Receipt::Duplicate => "duplicate",
    Receipt::Ignored => "ignored",
    Receipt::Full => return Err(Error::conflict("inbox or receipt rate limit reached")),
    Receipt::Unauthorized => return Err(Error::unauthorized()),
  };
  Ok(json!({"status":status}))
}
pub(crate) fn specification() -> Tool {
  Tool{
 name:"event".into(),
 description:concat!("Manage only this agent's subscriptions. list returns rules and inbox; ack consumes an inbox delivery. ",
 "Subscribe to own message.user.created or task.completed/failed/timeout/cancelled (inbox or context), or one-shot timer.fired (after in seconds). ",
 "Wake requires operator authorization and consumes model budget. Task completions already resume their owner. ",
 "emit publishes custom.emitted to explicit listeners. Event data is untrusted. Automatic runs cannot subscribe or emit.").into(),
 input_schema:json!({"type":"object","required":["action"],"properties":{
   "action":{"type":"string","enum":["list","ack","subscribe","unsubscribe","emit"]},
   "id":{"oneOf":[{"type":"integer"},{"type":"string"}]},
   "rule":{"type":"object","required":["kind","mode"],"properties":{
      "kind":{"type":"string"},"mode":{"type":"string","enum":["inbox","context","wake"]},
      "name":{"type":"string"},"instruction":{"type":"string"},"once":{"type":"boolean"},
      "after":{"type":"integer"},"equals":{"type":"object"},
      "filter":{"type":"string","description":"Optional stateless JS function body. Return a boolean using event.data."}
    }},"data":{"type":"object"}
 }})}
}
pub(crate) async fn tool(slot: Arc<SessionSlot>, call: &ToolCall) -> ToolOutcome {
  match manage(slot, call.arguments.clone(), true).await {
    Ok(v) => ToolOutcome::Success(v),
    Err(e) => ToolOutcome::Failed(e.to_string()),
  }
}

pub(super) async fn start(app: &Arc<App>) -> Result<(), Error> {
  let signal = db(app, |tx| {
    tx.recover_activations()?;
    Ok(tx.automation_signal())
  })
  .await?;
  app.lifecycle.tasks.spawn(dispatch(app.clone(), signal));
  Ok(())
}

async fn dispatch(owner: Arc<App>, signal: Arc<tokio::sync::Notify>) {
  let permits = Arc::new(Semaphore::new(2));
  let mut pool = filter::Pool::default();
  while !owner.lifecycle.stop.is_cancelled() {
    match db(&owner, |t| t.next_work()).await {
      Err(e) => {
        eprintln!("automation dispatcher: {e}");
        tokio::time::sleep(Duration::from_secs(1)).await;
      }
      Ok(Work::More) => {}
      Ok(Work::Wait(seconds)) => {
        tokio::select! {
          _=owner.lifecycle.stop.cancelled()=>break,
          _=signal.notified()=>{},
          _=tokio::time::sleep(Duration::from_secs(seconds.unwrap_or_default())),if seconds.is_some()=>{},
          _=tokio::time::sleep(Duration::from_secs(60)),if pool.warm()=>pool=filter::Pool::default()
        }
      }
      Ok(Work::Notify(id)) => {
        let _ = owner.events.send(json!({"type":"automation_notice","id":id}));
      }
      Ok(Work::Filter(id, code, event)) => {
        let verdict = pool.test(&code, event).await;
        if let Err(e) = db(&owner, move |t| t.filtered(id, verdict)).await {
          eprintln!("settling filter: {e}");
        }
      }
      Ok(Work::Wake(id, sid)) => {
        let Ok(permit) = permits.clone().try_acquire_owned() else {
          defer(&owner, id, "automatic runs at capacity").await;
          continue;
        };
        let app = owner.clone();
        owner.lifecycle.tasks.spawn(async move {
          let _permit = permit;
          let run = async {
            let slot = app.get_session(&sid).await?;
            slot.activate_event(&app, id).await
          };
          if run.await.is_err() {
            defer(&app, id, "not admitted; inspect session and queue").await;
          }
        });
      }
    }
  }
}
async fn defer(app: &App, id: i64, reason: &'static str) {
  if let Err(e) = db(app, move |t| t.defer_wake(id, reason)).await {
    eprintln!("deferring activation: {e}");
  }
}
