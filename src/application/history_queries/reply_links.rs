//! Wish editor reference metadata and chat-bubble visibility. The engine only pairs turns.
use crate::protocol::ContentBlock;
use crate::session::{SessionError, SessionReader, history::query::HistoryCursor};
use serde_json::{Value, json};

fn visible(content: &[ContentBlock]) -> bool {
  content.iter().any(|block| match block {
    ContentBlock::Text { text } => !text.trim().is_empty(),
    ContentBlock::Image { .. }
    | ContentBlock::ImageRef { .. }
    | ContentBlock::Media { .. }
    | ContentBlock::MediaRef { .. } => true,
  })
}

pub(crate) fn read(
  reader: &SessionReader,
  source: String,
  cursor: Option<HistoryCursor>,
) -> Result<(Vec<Value>, Option<HistoryCursor>), SessionError> {
  if source.is_empty()
    || source.len() > 100
    || !source.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
  {
    return Err(SessionError::InvalidHistoryQuery("invalid reply query".into()));
  }
  let (rows, next) =
    reader.completed_replies(format!("$.reference_sources.{source}"), cursor, 50, visible)?;
  let items = rows
    .into_iter()
    .map(|row| json!({"input":row.input,"reply":row.reply,"references":row.metadata["references"]}))
    .collect();
  Ok((items, next))
}
