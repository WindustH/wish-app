//! Bookmark coordinates address displayed message blocks, including the user's original draft.
//! Keep this projection aligned with wish-web's orderedUserContent/userBubbles; wire content can
//! contain expanded reply descriptions and adjacent text blocks that the reader never sees.
use crate::protocol::{ContentBlock, Message};
use serde_json::Value;

fn native(content: &[ContentBlock]) -> Vec<Option<String>> {
  content
    .iter()
    .map(|block| match block {
      ContentBlock::Text { text } => Some(text.clone()),
      _ => None,
    })
    .collect()
}
fn user(metadata: &Value, content: &[ContentBlock]) -> Vec<Option<String>> {
  let attachments = metadata["attachments"].as_array();
  let parts = if let Some(parts) = metadata["input_parts"].as_array() {
    let references = metadata["references"].as_array();
    parts
      .iter()
      .filter_map(|part| match part["type"].as_str() {
        Some("text") => part["text"].as_str().map(|s| Some(s.to_owned())),
        Some("reference") => part["index"]
          .as_u64()
          .and_then(|index| references.and_then(|r| r.get(index as usize)))
          .map(|_| None),
        _ => part["index"]
          .as_u64()
          .and_then(|index| attachments.and_then(|a| a.get(index as usize)))
          .map(|_| None),
      })
      .collect()
  } else {
    native(content)
  };
  let mut bubbles: Vec<Option<String>> = Vec::new();
  for part in parts {
    if let Some(text) = part {
      if text.is_empty() {
        continue;
      }
      if let Some(Some(previous)) = bubbles.last_mut() {
        previous.push_str(&text);
      } else {
        bubbles.push(Some(text));
      }
    } else {
      bubbles.push(None);
    }
  }
  bubbles.retain(|part| part.as_ref().is_none_or(|text| !text.trim().is_empty()));
  bubbles
}
pub(super) fn blocks(message: &Message) -> Option<Vec<Option<String>>> {
  match message {
    Message::User { content, metadata } => Some(user(metadata, content)),
    Message::Assistant { content, .. } => Some(native(content)),
    _ => None,
  }
}
