//! One renderer for actual deliveries and operator previews. Templates are data, not programs.
use super::Rule;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

#[derive(Clone, Copy, Default, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Format {
  #[default]
  Compact,
  Template,
  Json,
  Raw,
}
#[derive(Clone, Copy, Default, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Scope {
  #[default]
  Run,
  Each,
}
#[derive(Clone, Default, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
pub(crate) struct Presentation {
  pub format: Format,
  pub template: String,
  pub scope: Scope,
  // None = keep, zero = only this run, positive = last N per subscription.
  pub keep: Option<u16>,
  pub merge_ms: u32,
  pub group_by: String,
  pub queue_busy: bool,
}

pub(crate) fn field_allowed(key: &str) -> bool {
  matches!(key, "id" | "time" | "type" | "source" | "data")
    || key.strip_prefix("data.").is_some_and(|k| {
      !k.is_empty()
        && k.len() <= 128
        && k.chars().all(|c| c.is_alphanumeric() || c == '_' || c == '-')
    })
}
pub(crate) fn get<'a>(event: &'a Value, key: &str) -> Option<&'a Value> {
  match key.strip_prefix("data.") {
    Some(name) => event["data"].get(name),
    None => event.get(key),
  }
}
fn safe(value: &Value) -> String {
  value.to_string().replace('\u{2028}', "\\u2028").replace('\u{2029}', "\\u2029")
}
fn fill(template: &str, event: &Value) -> Result<String, &'static str> {
  let mut rest = template;
  let mut keys = std::collections::HashSet::new();
  let mut out = String::new();
  while let Some((before, after)) = rest.split_once("{{") {
    let (field, tail) = after.split_once("}}").ok_or("unclosed field")?;
    let key = field.trim();
    if before.contains("}}") || !field_allowed(key) || !keys.insert(key) || keys.len() > 16 {
      return Err(
        "expected up to 16 distinct {{data.key}}, {{id}}, {{type}}, {{time}} or {{source}} fields",
      );
    }
    out.push_str(before);
    if let Some(v) = get(event, key).filter(|v| !v.is_null() && *v != "") {
      if let Some(lines) = v.as_array() {
        out.push_str(&lines.iter().map(safe).collect::<Vec<_>>().join("\n"));
      } else {
        out.push_str(&safe(v));
      }
    }
    rest = tail;
  }
  if rest.contains("}}")
    || keys.is_empty()
    || keys.contains("data") && keys.iter().any(|k| k.starts_with("data."))
  {
    return Err("use a field like {{data.text}}; do not mix data with individual data keys");
  }
  out.push_str(rest);
  Ok(out.lines().filter(|s| !s.trim().is_empty()).collect::<Vec<_>>().join("\n"))
}
impl Presentation {
  pub fn validate(&self, rule: &Rule) -> Result<(), &'static str> {
    if !matches!(rule.mode.as_str(), "context" | "wake") {
      return Err("expected wake or context subscription");
    }
    if self.template.len() > 2048 || self.keep.is_some_and(|n| n > 1000) || self.merge_ms > 30000 {
      return Err("template up to 2048 bytes, keep 0–1000, merge_ms 0–30000");
    }
    if self.format == Format::Template {
      fill(&self.template, &Value::Null)?;
    }
    if (self.merge_ms > 0 || self.queue_busy) && rule.mode != "wake" {
      return Err("queue and merge require wake mode");
    }
    if !self.group_by.is_empty()
      && !(field_allowed(&self.group_by) && self.group_by.starts_with("data."))
    {
      return Err("group_by requires data.key");
    }
    if self.merge_ms > 0 && rule.kind == "external.received" && self.group_by.is_empty() {
      return Err(
        "external merging requires a per-conversation data.key; missing keys are never merged",
      );
    }
    Ok(())
  }
  pub fn render(
    &self,
    rule: &Rule,
    owner: &str,
    fields: &[String],
    event: &Value,
  ) -> (String, String) {
    let wake = rule.mode == "wake";
    let visible = rule.visible(event, owner, fields);
    let instruction = if rule.instruction.trim().is_empty() {
      String::new()
    } else {
      format!("Subscription instruction: {}\n", rule.instruction)
    };
    let (inline, temporary) = if self.scope == Scope::Each {
      (instruction, String::new())
    } else {
      (String::new(), instruction)
    };
    let tag = match (wake, rule.kind.as_str()) {
      (true, "external.received") => "external",
      (false, "external.received") => "context · external",
      (true, "custom.emitted") => "custom",
      (false, "custom.emitted") => "context · custom",
      (true, _) => "wake",
      (false, _) => "context",
    };
    let body = match self.format {
      Format::Template => fill(&self.template, event).unwrap_or_default(),
      Format::Raw => safe(event),
      Format::Json => safe(&visible),
      Format::Compact => {
        let mut parts = vec![];
        let label = if rule.name.trim().is_empty() { &rule.kind } else { &rule.name };
        parts.push(safe(&json!(label)));
        for k in ["source", "time", "id"] {
          if let Some(v) = visible.get(k) {
            parts.push(format!("{k}={}", safe(v)));
          }
        }
        if fields.iter().any(|f| f == "type") && label != &rule.kind {
          parts.push(rule.kind.clone());
        }
        if let Some(data) = visible.get("data") {
          if data.as_object().is_some_and(|o| o.len() == 1 && o.contains_key("text")) {
            parts.push(safe(&data["text"]));
          } else if data != &json!({}) {
            parts.push(safe(data));
          }
        }
        parts.join(" ")
      }
    };
    let body = if body.trim().is_empty() { "[no matching fields]" } else { &body };
    (format!("{inline}[{tag}] {body}"), temporary)
  }
  pub fn group(&self, event: &Value) -> Option<String> {
    if self.group_by.is_empty() {
      return Some(String::new());
    }
    let key = get(event, &self.group_by)?;
    (key.is_number() || key.as_str().is_some_and(|s| !s.trim().is_empty())).then(|| safe(key))
  }
}
