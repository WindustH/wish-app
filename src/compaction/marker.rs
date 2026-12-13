//! Wish's history pointer is application text, never an instruction supplied by the runtime.
use crate::{protocol::Message, session::GenerationId};

pub(super) fn annotate(
  existing: Option<Message>,
  compaction_seq: u64,
  previous: GenerationId,
  active: GenerationId,
) -> Message {
  if let Some(mut message) = existing {
    append_compaction_marker(&mut message, compaction_seq, previous, active);
    return message;
  }
  Message::Developer {
    metadata: serde_json::json!({
      "source": "wish_compaction_notice",
      "compaction_sequence": compaction_seq,
      "previous_generation": previous.0,
      "active_generation": active.0,
    }),
    fixed: Some(false),
    content: vec![crate::protocol::ContentBlock::Text {
      text: compaction_marker_text(compaction_seq, previous, active),
    }],
  }
}
fn compaction_marker_text(
  compaction_seq: u64,
  previous: GenerationId,
  active: GenerationId,
) -> String {
  format!(
    "[Context compacted at history #{compaction_seq}, generation {} -> {}. Earlier messages remain available via history.]",
    previous.0, active.0
  )
}

fn append_compaction_marker(
  message: &mut Message,
  compaction_seq: u64,
  previous: GenerationId,
  active: GenerationId,
) {
  use crate::protocol::ContentBlock;
  let note = compaction_marker_text(compaction_seq, previous, active);
  match message {
    Message::User { content, .. } | Message::Developer { content, .. } => {
      if let Some(ContentBlock::Text { text }) = content.last_mut() {
        if !text.is_empty() {
          text.push_str("\n\n");
        }
        text.push_str(&note);
      } else {
        content.push(ContentBlock::Text { text: note });
      }
    }
    _ => {}
  }
}
