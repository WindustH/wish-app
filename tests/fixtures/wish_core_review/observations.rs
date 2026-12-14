pub(super) async fn review_fixture() {
  use crate::{
    protocol::model_use::tool::Tool,
    session::{Session, SessionConfig},
  };
  let session = Session::new(SessionConfig::new("fixture")).unwrap();
  let sender = session.create_sender();
  let reader = session.reader().clone();
  let (events, _) = tokio::sync::broadcast::channel(8);
  let state = Arc::new(Mutex::new(InstructionState::default()));
  let original = session.build_request().unwrap();
  let mut request = original.clone();
  request.tools.push(Tool {
    name: "first".into(),
    description: String::new(),
    input_schema: serde_json::json!({}),
  });
  let observer = || {
    InstructionObserver::new(
      sender.clone(),
      reader.clone(),
      events.clone(),
      state.clone(),
    )
  };
  observer().record(&original, &request).await.unwrap();
  let first = reader.get_history().len().unwrap();
  for index in 0..300 {
    sender
      .record_application_event(serde_json::json!({"type":"unrelated","index":index}))
      .unwrap();
  }
  let after_unrelated = reader.get_history().len().unwrap();
  // Rebuilding model wrappers must share the same cursor and current instruction state.
  observer().record(&original, &request).await.unwrap();
  assert_eq!(reader.get_history().len().unwrap(), after_unrelated);
  assert_eq!(state.lock().unwrap().next_sequence, after_unrelated);
  request.tools[0].name = "second".into();
  observer().record(&original, &request).await.unwrap();
  request.tools[0].name = "first".into();
  observer().record(&original, &request).await.unwrap();
  assert_eq!(
    reader.get_history().len().unwrap(),
    after_unrelated + 2,
    "A -> B -> A records both changes"
  );
  // Another writer's newer assignment is authoritative even across a warmed cursor.
  sender.record_application_event(serde_json::json!({"type":"model_instruction","key":"可用工具定义","operation":"remove","instruction":{}})).unwrap();
  observer().record(&original, &request).await.unwrap();
  assert_eq!(reader.get_history().len().unwrap(), after_unrelated + 4);
  assert!(first > 0);
  // Reopening seeds from durable history once, without emitting duplicate observations.
  let reopened = Arc::new(Mutex::new(InstructionState::default()));
  InstructionObserver::new(sender, reader.clone(), events, reopened)
    .record(&original, &request)
    .await
    .unwrap();
  assert_eq!(reader.get_history().len().unwrap(), after_unrelated + 4);
}
