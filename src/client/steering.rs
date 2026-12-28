//! A Responses connection has a single active lane in Wish. Sending the frame
//! irrevocably changes ownership: only an explicit negative acknowledgement
//! permits a local restart. Keep the socket out of the idle pool until resolved.
use crate::protocol::{StopReason, error::Error, model_use::incremental::IncrementalProtocol};
use serde_json::{Value, json};
use std::collections::BTreeMap;

pub(crate) enum Decision {
  Continue,
  Declined,
  Successor(String),
  Supply(Value),
}
#[derive(Default)]
pub(crate) struct Steering {
  pub parent: Option<String>,
  pub submitted: bool,
  pub declined: bool,
  accepted: Option<String>,
  terminal: Option<StopReason>,
  required_sent: bool,
  calls: BTreeMap<String, String>,
  controls: Option<Value>,
}
pub(crate) fn supports_model(model: &str) -> bool {
  model == "gpt-6" || model.starts_with("gpt-6-") || model.starts_with("gpt-6.")
}
pub(crate) const UNCONFIRMED: &str = "wish.steering_unconfirmed";
pub(crate) fn unknown() -> Error {
  Error::Upstream {
    status: None,
    code: Some(UNCONFIRMED.into()),
    message: "Cannot confirm OpenAI steering delivery. Check the conversation before continuing."
      .into(),
    retry_after_ms: None,
  }
}
impl Steering {
  pub fn successor(self, id: String) -> Self {
    Self { parent: Some(id), controls: self.controls, ..Self::default() }
  }
  pub fn from_create(data: &[u8]) -> Option<Self> {
    let mut body: Value = serde_json::from_slice(data).ok()?;
    let model = body["model"].as_str()?;
    if !supports_model(model)
      || body["type"] != "response.create"
      || ["conversation", "context_management", "stream_id", "background"]
        .iter()
        .any(|k| !body[*k].is_null())
    {
      return None;
    }
    body.as_object_mut()?.remove("input");
    Some(Self { controls: Some(body), ..Self::default() })
  }
  pub fn frame(&mut self, text: &str) -> Result<Value, Error> {
    let parent = self.parent.as_deref().ok_or_else(unknown)?;
    if self.submitted || self.terminal.is_some() {
      return Err(unknown());
    }
    self.submitted = true;
    Ok(json!({"type":"response.steer","previous_response_id":parent,"input":text}))
  }
  pub fn terminal(&mut self, reason: StopReason) {
    self.terminal = Some(reason)
  }
  pub fn inspect(&mut self, value: &Value) -> Result<Decision, Error> {
    let ty = value["type"].as_str().unwrap_or_default();
    if !value["stream_id"].is_null() {
      return Err(unknown());
    }
    if ty == "response.created" {
      let id =
        IncrementalProtocol::ResponsesWebsocket.response_id(value, true).ok_or_else(unknown)?;
      if self.parent.is_none() {
        self.parent = Some(id.to_owned());
        return Ok(Decision::Continue);
      }
      let prev = &value["response"]["previous_response_id"];
      if self.accepted.is_none()
        || self.parent.as_deref() == Some(id)
        || (!prev.is_null() && prev.as_str() != self.parent.as_deref())
        || !matches!(
          self.terminal,
          Some(StopReason::Stop | StopReason::Continue | StopReason::Steered | StopReason::ToolUse)
        )
        || self.terminal == Some(StopReason::ToolUse) && !self.required_sent
      {
        return Err(unknown());
      }
      return Ok(Decision::Successor(id.to_owned()));
    }
    if !ty.starts_with("response.steer.") {
      if self.terminal.is_some() {
        return Err(unknown());
      }
      if self.submitted
        && let Some(id) = value["response"]["id"].as_str()
        && Some(id) != self.parent.as_deref()
      {
        return Err(unknown());
      }
      if ty == "response.output_item.added" && value["item"]["type"] == "function_call" {
        let item = &value["item"];
        if let (Some(call), Some(name)) = (item["call_id"].as_str(), item["name"].as_str()) {
          self.calls.insert(call.to_owned(), name.to_owned());
        }
      }
      return Ok(Decision::Continue);
    }
    let steer = &value["steer"];
    if !self.submitted || steer["previous_response_id"].as_str() != self.parent.as_deref() {
      return Err(unknown());
    }
    let id = steer["id"].as_str().filter(|v| !v.is_empty());
    if self.accepted.is_some() && self.accepted.as_deref() != id {
      return Err(unknown());
    }
    match ty {
      "response.steer.accepted" if self.accepted.is_none() => {
        self.accepted = Some(id.ok_or_else(unknown)?.to_owned());
        Ok(Decision::Continue)
      }
      "response.steer.failed" if value["error"]["code"].is_string() => {
        self.declined = true;
        Ok(Decision::Declined)
      }
      "response.steer.pending"
        if self.accepted.is_some()
          && self.terminal == Some(StopReason::ToolUse)
          && !self.required_sent
          && value["reason"] == "waiting_for_required_input" =>
      {
        let mut input = Vec::new();
        // No tool from this still-streaming batch has been admitted. Match
        // the local interruption projection: pair each with cancelled only.
        for stub in value["required_input"].as_array().ok_or_else(unknown)? {
          let call = stub["call_id"].as_str().ok_or_else(unknown)?;
          if stub["type"] != "function_call_output"
            || self.calls.remove(call).ok_or_else(unknown)? != stub["name"]
          {
            return Err(unknown());
          }
          input.push(json!({"type":"function_call_output","call_id":call,"output":r#"{"status":"cancelled"}"#}));
        }
        if input.is_empty() || !self.calls.is_empty() {
          return Err(unknown());
        }
        let mut request = self.controls.clone().ok_or_else(unknown)?;
        request["previous_response_id"] = json!(self.parent);
        request["input"] = Value::Array(input);
        self.required_sent = true;
        Ok(Decision::Supply(request))
      }
      _ => Err(unknown()),
    }
  }
}
