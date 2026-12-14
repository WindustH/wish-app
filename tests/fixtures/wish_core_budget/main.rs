use serde_json::{Value, json};
use std::{collections::VecDeque, path::Path, sync::Mutex};
use wish_core::{
  Error,
  executor::{
    ExecutionControl, compaction,
    model::{CallResponse, ModelCaller, ModelStream},
    run as run_session,
    tool::ToolExecutor,
  },
  protocol::{ContentBlock, Message, Request, Response, StopReason, StreamEvent, Usage},
  session::{
    CompactionConfig, RunOutcome, Session, SessionConfig, SessionError, SessionEvent,
    SessionSender, SessionState, ToolCall, ToolOutcome,
  },
  storage::{Storage, StorageOptions},
};

struct NoStream;
impl ModelStream for NoStream {
  async fn next(&mut self) -> Result<Option<StreamEvent>, Error> {
    unreachable!("replies are buffered")
  }
}

#[derive(Default)]
struct Model {
  turns: Mutex<VecDeque<Response>>,
  summaries: Mutex<VecDeque<Response>>,
  summary_caps: Mutex<Vec<Option<u64>>>,
}
impl ModelCaller for Model {
  type Stream = NoStream;

  async fn validate_request(&self, request: &Request) -> Result<(), Error> {
    wish_core::protocol::model_use::context::find_replay_unit_boundaries(&request.conversation)?;
    Ok(())
  }

  async fn call(&self, request: &Request) -> Result<CallResponse<Self::Stream>, Error> {
    let summary = request.conversation.iter().any(|message| {
      matches!(message, Message::User { metadata, .. } if metadata["source"] == "wish_request_compaction")
    });
    let reply = if summary {
      self
        .summary_caps
        .lock()
        .unwrap()
        .push(request.max_output_tokens);
      &self.summaries
    } else {
      &self.turns
    }
    .lock()
    .unwrap()
    .pop_front()
    .expect("unexpected extra model request");
    Ok(CallResponse::Complete(Box::new(reply)))
  }
}

#[derive(Default)]
struct Tools(Option<SessionSender>);
impl ToolExecutor for Tools {
  fn accepts_unadvertised_call(&self, name: &str) -> bool {
    name == "fake"
  }
  async fn execute(&self, _call: &ToolCall, _control: &ExecutionControl) -> ToolOutcome {
    self
      .0
      .as_ref()
      .expect("unexpected tool execution")
      .enqueue_message(user("late input"))
      .unwrap();
    ToolOutcome::Success(serde_json::json!({"ok": true}))
  }
}

fn user(text: &str) -> Message {
  Message::User {
    content: vec![ContentBlock::Text { text: text.into() }],
    metadata: Default::default(),
  }
}
fn reply(text: &str, stop_reason: StopReason, output_tokens: Option<u64>) -> Response {
  Response {
    messages: vec![Message::Assistant {
      content: vec![ContentBlock::Text { text: text.into() }],
      metadata: Default::default(),
      phase: None,
    }],
    stop_reason,
    usage: Usage {
      input_tokens: Some(20),
      output_tokens,
      ..Default::default()
    },
    account_state: None,
  }
}

fn summary_budget_validation() {
  let original = SessionConfig::new("offline");
  let mut legacy = serde_json::to_value(&original).unwrap();
  legacy["run"].as_object_mut().unwrap().remove("budget");
  let decoded: SessionConfig = serde_json::from_value(legacy.clone()).unwrap();
  assert_eq!(decoded.run.budget.speculative_summary_segments, 2);
  assert_eq!(decoded.run.budget.mandatory_summary_segments, 4);
  for (field, invalid_high) in [
    ("speculative_summary_segments", 5),
    ("mandatory_summary_segments", 9),
    ("speculative_summary_output_tokens", 65_537),
    ("mandatory_summary_output_tokens", 131_073),
  ] {
    for value in [0, invalid_high] {
      let mut document = legacy.clone();
      document["run"]["budget"] = serde_json::json!({ (field): value });
      let decoded: SessionConfig = serde_json::from_value(document).unwrap();
      assert!(
        matches!(Session::new(decoded), Err(SessionError::InvalidRunBudget(message)) if message.contains(field))
      );
    }
  }
}

async fn long_conversation_ends_on_stop() {
  const TURNS: usize = 270;
  let mut session = Session::new(SessionConfig::new("offline")).unwrap();
  session
    .create_sender()
    .enqueue_message(user("initial input"))
    .unwrap();
  let model = Model {
    turns: Mutex::new(
      (1..=TURNS)
        .map(|turn| {
          let stop = if turn == TURNS {
            StopReason::Stop
          } else {
            StopReason::Continue
          };
          reply("response", stop, Some(1))
        })
        .collect(),
    ),
    ..Default::default()
  };
  let outcome = run_session(
    &model,
    &mut session,
    &Tools::default(),
    &ExecutionControl::new(),
    |_| {},
  )
  .await
  .unwrap();
  assert!(matches!(outcome, RunOutcome::Completed), "{outcome:?}");
  assert!(matches!(session.get_state(), SessionState::Idle));
  assert_eq!(
    session.reader().get_model_calls().len().unwrap(),
    TURNS as u64
  );
  assert!(model.turns.lock().unwrap().is_empty());
}

async fn old_config_does_not_limit_turns() {
  let mut saved = serde_json::to_value(SessionConfig::new("offline")).unwrap();
  saved["run"]["budget"]["max_model_turns"] = json!(1);
  saved["run"]["budget"]["speculative_summary_segments"] = json!(3);
  let config: SessionConfig = serde_json::from_value(saved).unwrap();
  assert_eq!(config.run.budget.speculative_summary_segments, 3);
  assert!(
    serde_json::to_value(&config).unwrap()["run"]["budget"]
      .get("max_model_turns")
      .is_none()
  );
  let mut session = Session::new(config).unwrap();
  let sender = session.create_sender();
  sender.enqueue_message(user("initial input")).unwrap();
  let model = Model {
    turns: Mutex::new(
      [
        reply("continuing", StopReason::Continue, Some(1)),
        Response {
          messages: vec![Message::ToolUse {
            metadata: Default::default(),
            call_id: "call-1".into(),
            name: "fake".into(),
            arguments: json!({}),
          }],
          ..reply("unused", StopReason::ToolUse, Some(1))
        },
        reply("done", StopReason::Stop, Some(1)),
      ]
      .into(),
    ),
    ..Default::default()
  };
  let outcome = run_session(
    &model,
    &mut session,
    &Tools(Some(sender)),
    &ExecutionControl::new(),
    |_| {},
  )
  .await
  .unwrap();
  assert!(matches!(outcome, RunOutcome::Completed), "{outcome:?}");
  assert_eq!(session.reader().get_model_calls().len().unwrap(), 3);
  assert_eq!(
    session.get_queue_head(),
    2,
    "input queued during the tool must be consumed"
  );
  assert!(
    session
      .build_request()
      .unwrap()
      .conversation
      .iter()
      .any(|message| {
        matches!(message, Message::ToolResult { call_id, .. } if call_id == "call-1")
      })
  );
}

async fn reopen_legacy_suspension(path: &Path) {
  const ID: &str = "format-21";
  // Use real storage for the surrounding record and suspended outcome reference. Write the
  // historical JSON directly, so the test cannot pass just by round-tripping today's writer.
  {
    let db = Storage::open(path, StorageOptions::default()).unwrap();
    let mut session = Session::create(db.clone(), ID, SessionConfig::new("offline")).unwrap();
    session
      .create_sender()
      .enqueue_message(user("waiting before upgrade"))
      .unwrap();
    session.finish_run(RunOutcome::Interrupted).unwrap();
    drop(session);
    db.shutdown().unwrap();
  }
  let name = Session::build_key(ID);
  let legacy_event = br#"{"Finished":{"ModelTurnLimit":{"limit":1}}}"#;
  let expected: SessionEvent = serde_json::from_slice(legacy_event).unwrap();
  {
    let sql = rusqlite::Connection::open(path).unwrap();
    let bytes: Vec<u8> = sql
      .query_row(
        "SELECT value FROM wish_objects WHERE name = ?1",
        [&name],
        |row| row.get(0),
      )
      .unwrap();
    let mut header: Value = serde_json::from_slice(&bytes).unwrap();
    let event = header["state"]["Suspended"]["outcome"].as_i64().unwrap();
    let events = header["events"].as_str().unwrap();
    assert_eq!(sql.execute(
      "UPDATE wish_items SET value = ?1 WHERE list = (SELECT id FROM wish_list_keys WHERE name = ?2) AND position = ?3",
      rusqlite::params![legacy_event.as_slice(), events, event],
    ).unwrap(), 1);
    header["config"]["run"]["budget"]["max_model_turns"] = json!(1);
    assert_eq!(
      sql
        .execute(
          "UPDATE wish_objects SET value = ?1 WHERE name = ?2",
          rusqlite::params![serde_json::to_vec(&header).unwrap(), &name],
        )
        .unwrap(),
      1
    );
  }

  let db = Storage::open(path, StorageOptions::default()).unwrap();
  let mut session = Session::load(db, ID).unwrap();
  let SessionState::Suspended { outcome } = *session.get_state() else {
    panic!("legacy session should remain stopped");
  };
  let read_event = || {
    let stored = session.reader().get_event(outcome).unwrap().unwrap();
    assert_eq!(
      serde_json::to_value(&*stored).unwrap(),
      serde_json::to_value(&expected).unwrap()
    );
  };
  read_event();
  let model = Model {
    turns: Mutex::new(
      [
        reply("after resume", StopReason::Continue, Some(1)),
        reply("finished", StopReason::Stop, Some(1)),
      ]
      .into(),
    ),
    ..Default::default()
  };
  let control = ExecutionControl::new();
  assert!(matches!(
    run_session(&model, &mut session, &Tools::default(), &control, |_| {}).await,
    Err(SessionError::Suspended)
  ));
  assert_eq!(session.get_queue_head(), 0);
  session.resume().unwrap();
  let result = run_session(&model, &mut session, &Tools::default(), &control, |_| {})
    .await
    .unwrap();
  assert!(matches!(result, RunOutcome::Completed), "{result:?}");
  assert!(model.turns.lock().unwrap().is_empty());
  assert_eq!(session.get_queue_head(), 1);
  let stored = session.reader().get_event(outcome).unwrap().unwrap();
  assert_eq!(
    serde_json::to_value(&*stored).unwrap(),
    serde_json::to_value(&expected).unwrap()
  );
}

fn compaction_config() -> SessionConfig {
  let mut config = SessionConfig::new("offline");
  config.compaction = Some(CompactionConfig {
    trigger_tokens: 10_000,
    target_tokens: 8_000,
    segment_tokens: 1,
    estimator: Default::default(),
  });
  config
}

async fn warm_session(config: SessionConfig, messages: usize) -> Session {
  let mut session = Session::new(config).unwrap();
  let sender = session.create_sender();
  for _ in 0..messages {
    sender
      .enqueue_message(user("a complete unit used to seed compaction"))
      .unwrap();
  }
  let warming = Model {
    turns: Mutex::new([reply("warm", StopReason::Stop, Some(1))].into()),
    ..Default::default()
  };
  let outcome = run_session(
    &warming,
    &mut session,
    &Tools::default(),
    &ExecutionControl::new(),
    |_| {},
  )
  .await
  .unwrap();
  assert!(matches!(outcome, RunOutcome::Completed), "{outcome:?}");
  session
}

async fn context_rejection_can_recover() {
  let mut config = compaction_config();
  config.compaction.as_mut().unwrap().segment_tokens = 1_000;
  let mut session = warm_session(config, 2).await;
  let model = Model {
    turns: Mutex::new(
      [
        reply("too long", StopReason::ContextLengthExceeded, None),
        reply("continuing after recovery", StopReason::Continue, Some(1)),
        reply("done", StopReason::Stop, Some(1)),
      ]
      .into(),
    ),
    ..Default::default()
  };
  session.resume().unwrap();
  let before = session.get_active_generation().unwrap().id;
  let outcome = run_session(
    &model,
    &mut session,
    &Tools::default(),
    &ExecutionControl::new(),
    |_| {},
  )
  .await
  .unwrap();
  assert!(matches!(outcome, RunOutcome::Completed), "{outcome:?}");
  assert_ne!(
    before,
    session.get_active_generation().unwrap().id,
    "recovery really happened"
  );
  assert!(model.turns.lock().unwrap().is_empty());
}

async fn summary_limits_apply_only_at_cutover() {
  // Exhaust the segment limit, then test missing usage both with no request cap and
  // with an explicit cap that must be tightened even on the first request.
  for (segments, output_tokens, inherited_cap, sent_cap) in [
    (1, Some(2), None, None),
    (4, None, None, None),
    (4, None, Some(500), Some(16)),
  ] {
    let mut config = compaction_config();
    config.max_output_tokens = inherited_cap;
    config.run.budget.mandatory_summary_segments = segments;
    config.run.budget.mandatory_summary_output_tokens = 16;
    let mut session = warm_session(config, 2).await;
    let model = Model {
      turns: Mutex::new([reply("done", StopReason::Stop, Some(1))].into()),
      summaries: Mutex::new(
        [reply(
          "partial",
          StopReason::MaxOutputLengthExceeded,
          output_tokens,
        )]
        .into(),
      ),
      ..Default::default()
    };
    session.resume().unwrap();
    let outcome = run_session(&model, &mut session, &Tools::default(), &ExecutionControl::new(), |_| {}).await.unwrap();
    assert!(matches!(outcome, RunOutcome::Completed));
    assert!(model.summary_caps.lock().unwrap().is_empty());
    let mut failed_summary = false;
    let outcome = compaction::compact(
      &model,
      &mut session,
      &ExecutionControl::new(),
      |event| {
        failed_summary |= matches!(
          event,
          SessionEvent::CompactionSummaryFailed {
            outcome: RunOutcome::StreamFailed(_)
          }
        );
      },
    )
    .await
    .unwrap();
    assert!(matches!(outcome, RunOutcome::StreamFailed(_)), "{outcome:?}");
    assert!(failed_summary);
    assert_eq!(*model.summary_caps.lock().unwrap(), [sent_cap]);
  }
}

async fn missing_summary_usage_still_spends_budget() {
  let mut config = compaction_config();
  config.max_output_tokens = Some(4);
  config.run.budget.mandatory_summary_segments = 8;
  config.run.budget.mandatory_summary_output_tokens = 9;
  let mut session = warm_session(config, 2).await;
  let model = Model {
    summaries: Mutex::new(
      [
        reply("first part", StopReason::MaxOutputLengthExceeded, None),
        reply("second part", StopReason::MaxOutputLengthExceeded, Some(2)),
        reply("third part", StopReason::MaxOutputLengthExceeded, None),
      ]
      .into(),
    ),
    ..Default::default()
  };
  let before = session.get_active_generation().unwrap().id;
  let outcome = compaction::compact(&model, &mut session, &ExecutionControl::new(), |_| {})
    .await
    .unwrap();
  let RunOutcome::StreamFailed(partial) = outcome else {
    panic!("expected a capped summary, got {outcome:?}");
  };
  assert!(
    partial.usage.output_tokens.is_none(),
    "do not report assumed use as actual usage"
  );
  assert_eq!(partial.get_replay_messages().len(), 3);
  assert_eq!(
    *model.summary_caps.lock().unwrap(),
    [Some(4), Some(4), Some(3)]
  );
  assert_eq!(
    before,
    session.get_active_generation().unwrap().id,
    "do not commit partial summaries"
  );

  // Explicit compaction can retry the same span and successfully continue with reported usage.
  *model.summaries.lock().unwrap() = [
    reply("first part", StopReason::MaxOutputLengthExceeded, Some(4)),
    reply("finished", StopReason::Stop, Some(3)),
  ]
  .into();
  assert!(matches!(
    compaction::compact(&model, &mut session, &ExecutionControl::new(), |_| {})
      .await
      .unwrap(),
    RunOutcome::Completed
  ));
  assert_ne!(before, session.get_active_generation().unwrap().id);
}

async fn cutover_covers_all_closed_spans_with_bounded_calls() {
  let mut session = warm_session(compaction_config(), 17).await;
  let model = Model {
    summaries: Mutex::new(
      (0..8)
        .map(|_| reply("summary", StopReason::Stop, Some(1)))
        .collect(),
    ),
    ..Default::default()
  };
  let outcome = compaction::compact(&model, &mut session, &ExecutionControl::new(), |_| {})
    .await
    .unwrap();
  assert!(matches!(outcome, RunOutcome::Completed), "{outcome:?}");
  assert_eq!(model.summary_caps.lock().unwrap().len(), 8);
  assert_eq!(session.build_request().unwrap().conversation.iter().filter(|message| {
    matches!(message, Message::User { content, .. } if matches!(&content[0], ContentBlock::Text { text } if text.starts_with("a complete unit")))
  }).count(), 1, "all sixteen closed units are covered, only the last raw turn remains");
}

#[tokio::main(flavor = "current_thread")]
async fn main() {
  let db = std::env::args_os()
    .nth(1)
    .expect("path for the legacy SQLite fixture");
  summary_budget_validation();
  long_conversation_ends_on_stop().await;
  old_config_does_not_limit_turns().await;
  reopen_legacy_suspension(Path::new(&db)).await;
  context_rejection_can_recover().await;
  summary_limits_apply_only_at_cutover().await;
  missing_summary_usage_still_spends_budget().await;
  cutover_covers_all_closed_spans_with_bounded_calls().await;
}
