pub fn review_reply_queries() {
  use crate::protocol::{ContentBlock, Message};
  use serde_json::json;
  let mut session = Session::new(SessionConfig::new("fixture")).unwrap();
  for index in 0..55 {
    session.update(move |tx| {
      tx.append_message(Message::User {
        metadata: json!({"reference_sources":{"message_42":true},"references":[{"index":index}]}),
        content: vec![ContentBlock::Text { text: "quoted".into() }],
      }, EntryOrigin::Input)?;
      tx.append_message(Message::Assistant { phase: None, metadata: json!(null), content: vec![ContentBlock::Text { text: "answer".into() }] }, EntryOrigin::Model)?;
      tx.record_event(SessionEvent::Finished(RunOutcome::Completed))?;
      Ok(())
    }).unwrap();
  }
  // Failed and unfinished inputs must not attach to an unrelated later reply.
  session.update(|tx| {
    tx.append_message(Message::User { metadata: json!({"reference_sources":{"message_42":true}}), content: vec![] }, EntryOrigin::Input)?;
    tx.record_event(SessionEvent::Finished(RunOutcome::Interrupted))?;
    tx.append_message(Message::User { metadata: json!({"reference_sources":{"message_42":true}}), content: vec![] }, EntryOrigin::Input)?;
    Ok(())
  }).unwrap();
  let (first, next) = crate::reply_links::read(&session.reader(),"message_42".into(), None).unwrap();
  assert_eq!(first.len(), 48);
  assert_eq!(first[0]["references"][0]["index"], 54);
  let next = next.unwrap();
  // A completed run added after page one is excluded by the captured cursor.
  session.update(|tx| {
    tx.append_message(Message::Assistant { phase: None, metadata: json!(null), content: vec![] }, EntryOrigin::Model)?;
    tx.record_event(SessionEvent::Finished(RunOutcome::Completed))?;
    Ok(())
  }).unwrap();
  let (last, end) = crate::reply_links::read(&session.reader(),"message_42".into(), Some(next)).unwrap();
  assert_eq!(last.len(), 7); assert!(end.is_none());
  assert_eq!(last.last().unwrap()["references"][0]["index"], 0);
  assert!(crate::reply_links::read(&session.reader(),"bad.path".into(), None).is_err());
  assert!(crate::reply_links::read(&session.reader(),"message_other".into(), None).unwrap().0.is_empty());
}
