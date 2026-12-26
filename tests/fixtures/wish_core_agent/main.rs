use serde_json::json;
use std::{collections::VecDeque, future::Future, sync::Mutex};
use wish_core::executor::model::CallResponse;
use wish_core::protocol::model_use::{
  response::{StopReason, Usage},
  tool::Tool,
};
use wish_core::{
  Error,
  executor::{model::*, tool::*, *},
  protocol::{Message, Request, Response, StreamEvent},
  session::*,
};

fn block_on(future: impl Future<Output = ()>) {
  tokio::runtime::Builder::new_current_thread().enable_time().build().unwrap().block_on(future);
}
/// A session with the settings and conversation of `request`, imported as a fork or a new session
/// with initial messages is.
fn session_from(request: Request) -> Session {
  let mut config = SessionConfig::new(request.model);
  config.stream = request.stream;
  config.tools = request.tools;
  config.max_output_tokens = request.max_output_tokens;
  config.reasoning = request.reasoning;
  config.cache = request.cache;
  let mut session = Session::new(config).unwrap();
  let conversation = request.conversation.into_iter();
  session
    .import_history(conversation.map(|message| (message, EntryOrigin::Imported)).collect())
    .unwrap();
  session
}
/// Queues `message` through a sender, as input arrives while a session runs.
fn enqueue(session: &Session, message: Message) -> EntryId {
  session.create_sender().enqueue_message(message).unwrap()
}
/// Stores `message` as a context-only entry at the end of the active context, as importing a
/// summary does, and returns its ID.
fn context_entry(session: &mut Session, message: Message) -> EntryId {
  session.import_history(vec![(message, EntryOrigin::Context)]).unwrap();
  EntryId(session.reader().get_entries().len().unwrap() as usize - 1)
}
fn context() -> Session {
  let mut session = session_from(Request {
    stream: true,
    model: "test".into(),
    conversation: vec![],
    tools: vec![Tool { name: "test".into(), description: String::new(), input_schema: json!({}) }],
    tool_choice: None,
    max_output_tokens: None,
    reasoning: None,
    cache: None,
  });
  session.resume().unwrap();
  session
}
async fn run_session(
  model: &impl ModelCaller,
  session: &mut Session,
  executor: &impl ToolExecutor,
  control: &ExecutionControl,
  options: RunOptions,
  observe: impl FnMut(&SessionEvent) + Send,
) -> RunOutcome {
  let mut config = session.get_config().clone();
  config.run = options;
  session.set_config(config).unwrap();
  wish_core::executor::run(model, session, executor, control, observe).await.unwrap()
}
fn read_all<T: wish_core::storage::StoredValue>(list: wish_core::storage::ReadList<T>) -> Vec<T> {
  list.read_all().unwrap().iter().map(|item| item.as_ref().clone()).collect()
}
fn get_interruption(session: &Session) -> wish_core::protocol::model_use::stream::PartialResponse {
  read_all(session.reader().get_events())
    .into_iter()
    .find_map(|event| match event {
      SessionEvent::ResponseInterrupted(partial) => Some(*partial),
      _ => None,
    })
    .unwrap()
}
fn active_entries(session: &Session) -> Vec<EntryId> {
  let active = session.get_active_generation().unwrap().id;
  read_all(session.reader().get_generation_entry_ids(active).unwrap())
}
fn call(id: &str) -> Message {
  Message::ToolUse {
    metadata: Default::default(),
    call_id: id.into(),
    name: "test".into(),
    arguments: json!({}),
  }
}
fn response(messages: Vec<Message>, stop_reason: StopReason) -> Result<Response, Error> {
  Ok(Response { messages, stop_reason, usage: Usage::default(), account_state: None })
}
struct Script {
  replies: Mutex<VecDeque<Result<Response, Error>>>,
  histories: Mutex<Vec<usize>>,
}
impl Script {
  fn new(replies: Vec<Result<Response, Error>>) -> Self {
    Self { replies: Mutex::new(replies.into()), histories: Mutex::new(vec![]) }
  }
}
struct Events {
  events: VecDeque<Result<StreamEvent, Error>>,
  pending: bool,
  protocol: Option<wish_core::protocol::model_use::ModelUseProtocol>,
}
impl ModelStream for Events {
  fn create_accumulator(&self) -> wish_core::protocol::StreamAccumulator {
    self.protocol.map(wish_core::protocol::StreamAccumulator::for_protocol).unwrap_or_default()
  }
  async fn next(&mut self) -> Result<Option<StreamEvent>, Error> {
    match self.events.pop_front() {
      Some(event) => event.map(Some),
      None if self.pending => std::future::pending().await,
      None => Ok(None),
    }
  }
}
impl ModelCaller for Script {
  type Stream = Events;
  async fn call(&self, request: &Request) -> Result<CallResponse<Events>, Error> {
    use wish_core::protocol::BlockKind;
    self.histories.lock().unwrap().push(request.conversation.len());
    let response = self.replies.lock().unwrap().pop_front().expect("unexpected model call");
    if !request.stream {
      return response.map(|response| CallResponse::Complete(Box::new(response)));
    }
    let mut events = VecDeque::new();
    match response {
      Err(error) => {
        events.push_back(Ok(StreamEvent::BlockStart { index: 0, kind: BlockKind::Text }));
        events.push_back(Ok(StreamEvent::TextDelta { index: 0, delta: "provisional".into() }));
        events.push_back(Err(error));
      }
      Ok(response) => {
        for (index, message) in response.messages.into_iter().enumerate() {
          let index = index as u32;
          match message {
            Message::ToolUse { call_id, name, arguments, .. } => {
              events.push_back(Ok(StreamEvent::BlockStart { index, kind: BlockKind::ToolUse }));
              events.push_back(Ok(StreamEvent::ToolUseDelta {
                index,
                call_id: Some(call_id),
                name: Some(name),
                arguments: arguments.to_string(),
              }));
            }
            Message::Assistant { content, .. } => {
              events.push_back(Ok(StreamEvent::BlockStart { index, kind: BlockKind::Text }));
              for block in content {
                if let wish_core::protocol::ContentBlock::Text { text } = block {
                  events.push_back(Ok(StreamEvent::TextDelta { index, delta: text }));
                }
              }
            }
            _ => panic!("unsupported fixture message"),
          }
          events.push_back(Ok(StreamEvent::BlockEnd { index }));
          events.push_back(Ok(StreamEvent::BlockComplete { index }));
        }
        events.push_back(Ok(StreamEvent::Stop(response.stop_reason)));
      }
    }
    Ok(CallResponse::Stream(Events { events, pending: false, protocol: None }))
  }
}
struct Executor;
impl ToolExecutor for Executor {
  async fn execute(&self, call: &ToolCall, _: &ExecutionControl) -> ToolOutcome {
    ToolOutcome::Success(json!(call.call_id))
  }
}

fn multi_turn_history_includes_all_response_messages_and_tool_results() {
  block_on(async {
    let model = Script::new(vec![
      response(
        vec![
          Message::Assistant { phase: None, metadata: Default::default(), content: vec![] },
          call("a"),
          call("b"),
        ],
        StopReason::ToolUse,
      ),
      response(vec![call("c")], StopReason::ToolUse),
      response(
        vec![Message::Assistant { phase: None, metadata: Default::default(), content: vec![] }],
        StopReason::Stop,
      ),
    ]);
    let mut context = context();
    let mut boundaries = vec![];
    let result = run_session(
      &model,
      &mut context,
      &Executor,
      &ExecutionControl::new(),
      RunOptions::default(),
      |event| {
        if let SessionEvent::StableBoundary { turn } = event {
          boundaries.push(*turn);
        }
      },
    )
    .await;
    assert!(matches!(result, RunOutcome::Completed));
    assert_eq!(*model.histories.lock().unwrap(), vec![0, 5, 7]);
    assert_eq!(context.build_request().unwrap().conversation.len(), 8);
    assert_eq!(boundaries, vec![1, 2, 3]);
  });
}

fn partial_stream_failure_is_observable_but_not_accepted_or_retried() {
  block_on(async {
    let model = Script::new(vec![Err(Error::Malformed("broken stream".into()))]);
    let mut context = context();
    let (mut deltas, mut accepted, mut finished) = (0, 0, 0);
    let outcome = run_session(
      &model,
      &mut context,
      &Executor,
      &ExecutionControl::new(),
      RunOptions::default(),
      |event| match event {
        SessionEvent::ModelStream(StreamEvent::TextDelta { .. }) => deltas += 1,
        SessionEvent::ResponseAccepted { .. } => accepted += 1,
        SessionEvent::Finished(_) => finished += 1,
        _ => {}
      },
    )
    .await;
    assert!(matches!(outcome, RunOutcome::StreamFailed(_)));
    assert_eq!((deltas, accepted, finished), (1, 0, 1));
    assert!(context.build_request().unwrap().conversation.is_empty());
    assert_eq!(model.histories.lock().unwrap().len(), 1);
  });
}

fn failed_continuation_preserves_completed_segments() {
  block_on(async {
    let model = Script::new(vec![
      response(vec![Message::Assistant {
        phase: None,
        metadata: Default::default(),
        content: vec![wish_core::protocol::ContentBlock::Text { text: "completed first segment".into() }],
      }], StopReason::MaxOutputLengthExceeded),
      Err(Error::Malformed("continuation stream failed".into())),
    ]);
    let mut session = context();
    let outcome = run_session(&model, &mut session, &Executor, &ExecutionControl::new(), RunOptions::default(), |_| {}).await;
    let RunOutcome::StreamFailed(partial) = outcome else { panic!("expected failed continuation"); };
    assert!(serde_json::to_string(&partial.get_replay_messages()).unwrap().contains("completed first segment"));
    assert!(serde_json::to_string(&partial).unwrap().contains("provisional"));
    assert_eq!(model.histories.lock().unwrap().len(), 2);
  });
}

fn malformed_or_truncated_tool_batches_never_execute() {
  block_on(async {
    for (messages, reason) in [
      (vec![call("a"), call("a")], StopReason::ToolUse),
      (vec![call("a")], StopReason::Stop),
      (vec![], StopReason::ToolUse),
      (vec![call("a")], StopReason::MaxOutputLengthExceeded),
    ] {
      let mut replies = vec![response(messages, reason)];
      if reason == StopReason::MaxOutputLengthExceeded {
        replies.push(response(vec![], StopReason::Stop));
      }
      let model = Script::new(replies);
      let mut context = context();
      let mut started = 0;
      let outcome = run_session(
        &model,
        &mut context,
        &Executor,
        &ExecutionControl::new(),
        RunOptions::default(),
        |event| {
          if matches!(event, SessionEvent::ToolStarted(_)) {
            started += 1;
          }
        },
      )
      .await;
      if reason == StopReason::MaxOutputLengthExceeded {
        assert!(matches!(outcome, RunOutcome::Completed));
      } else {
        assert!(matches!(outcome, RunOutcome::Failed(_) | RunOutcome::ModelStopped(_)));
      }
      assert_eq!(started, 0);
      assert!(context.build_request().unwrap().conversation.is_empty());
    }
  });
}

struct CancelTool;
impl ToolExecutor for CancelTool {
  async fn execute(&self, _: &ToolCall, control: &ExecutionControl) -> ToolOutcome {
    control.cancel();
    ToolOutcome::Cancelled
  }
}
fn cancellation_pairs_every_accepted_call_without_starting_remaining_tools() {
  block_on(async {
    let model = Script::new(vec![
      response(vec![call("a"), call("b")], StopReason::ToolUse),
      response(vec![], StopReason::Stop),
    ]);
    let mut context = context();
    let mut started = 0;
    let result = run_session(
      &model,
      &mut context,
      &CancelTool,
      &ExecutionControl::new(),
      RunOptions { tools: ToolMode::Serial, ..Default::default() },
      |event| {
        if matches!(event, SessionEvent::ToolStarted(_)) {
          started += 1;
        }
      },
    )
    .await;
    assert!(matches!(result, RunOutcome::Interrupted));
    assert_eq!(started, 1);
    assert_eq!(context.build_request().unwrap().conversation.len(), 4);
    for message in &context.build_request().unwrap().conversation[2..] {
      assert!(
        matches!(message, Message::ToolResult { content, .. } if content["status"] == "cancelled")
      );
    }
  });
}

struct ParallelTool(tokio::sync::watch::Sender<bool>);
impl ToolExecutor for ParallelTool {
  async fn execute(&self, call: &ToolCall, _: &ExecutionControl) -> ToolOutcome {
    if call.call_id == "a" {
      let mut receiver = self.0.subscribe();
      receiver.wait_for(|ready| *ready).await.unwrap();
    } else {
      self.0.send_replace(true);
    }
    ToolOutcome::Success(json!(call.call_id))
  }
}
fn parallel_execution_progresses_concurrently_and_records_in_call_order() {
  block_on(async {
    let executor = ParallelTool(tokio::sync::watch::channel(false).0);
    let model = Script::new(vec![
      response(vec![call("a"), call("b")], StopReason::ToolUse),
      response(vec![], StopReason::Stop),
    ]);
    let mut context = context();
    let outcome = tokio::time::timeout(
      std::time::Duration::from_secs(1),
      run_session(
        &model,
        &mut context,
        &executor,
        &ExecutionControl::new(),
        RunOptions::default(),
        |_| {},
      ),
    )
    .await
    .unwrap();
    assert!(matches!(outcome, RunOutcome::Completed));
    let ids: Vec<_> = context
      .build_request()
      .unwrap()
      .conversation
      .iter()
      .filter_map(|message| match message {
        Message::ToolResult { call_id, .. } => Some(call_id.clone()),
        _ => None,
      })
      .collect();
    assert_eq!(ids, ["a", "b"]);
  });
}

struct PendingModel;
impl ModelCaller for PendingModel {
  type Stream = Events;
  async fn call(&self, _: &Request) -> Result<CallResponse<Events>, Error> {
    Ok(CallResponse::Stream(Events { events: VecDeque::new(), pending: true, protocol: None }))
  }
}

fn cancellation_wakes_pending_model_and_is_sticky() {
  block_on(async {
    let control = ExecutionControl::new();
    let mut context = context();
    let cancel = async {
      control.cancel();
    };
    let running =
      run_session(&PendingModel, &mut context, &Executor, &control, RunOptions::default(), |_| {});
    let (outcome, ()) = futures_util::future::join(running, cancel).await;
    assert!(matches!(outcome, RunOutcome::Interrupted));
    control.wait_for_cancellation().await;
    assert!(context.build_request().unwrap().conversation.is_empty());
  });
}

struct UnknownTool;
impl ToolExecutor for UnknownTool {
  async fn execute(&self, _: &ToolCall, _: &ExecutionControl) -> ToolOutcome {
    ToolOutcome::Unknown("connection lost after dispatch".into())
  }
}
fn unknown_side_effect_stops_run_and_does_not_replay_tool() {
  block_on(async {
    let model = Script::new(vec![
      response(vec![call("a"), call("b")], StopReason::ToolUse),
      response(vec![], StopReason::Stop),
    ]);
    let mut context = context();
    let mut started = 0;
    let outcome = run_session(
      &model,
      &mut context,
      &UnknownTool,
      &ExecutionControl::new(),
      RunOptions { tools: ToolMode::Serial, ..Default::default() },
      |event| {
        if matches!(event, SessionEvent::ToolStarted(_)) {
          started += 1;
        }
      },
    )
    .await;
    assert!(matches!(outcome, RunOutcome::ToolOutcomeUnknown));
    assert_eq!(started, 1);
    assert!(
      matches!(&context.build_request().unwrap().conversation[2], Message::ToolResult { content, .. } if content["status"] == "unknown")
    );
    assert!(
      matches!(&context.build_request().unwrap().conversation[3], Message::ToolResult { content, .. } if content["status"] == "cancelled")
    );
  });
}

fn ordinary_tool_failure_is_returned_to_model() {
  block_on(async {
    let mut unknown_call = call("a");
    if let Message::ToolUse { name, .. } = &mut unknown_call {
      *name = "missing".into();
    }
    let model = Script::new(vec![
      response(vec![unknown_call], StopReason::ToolUse),
      response(vec![], StopReason::Stop),
    ]);
    let mut context = context();
    let result = run_session(
      &model,
      &mut context,
      &Executor,
      &ExecutionControl::new(),
      RunOptions::default(),
      |_| {},
    )
    .await;
    assert!(matches!(result, RunOutcome::Completed));
    assert!(
      matches!(&context.build_request().unwrap().conversation[1], Message::ToolResult { content, .. } if content["status"] == "failed")
    );
  });
}

fn tool_result_projection_preserves_json_and_empty_results() {
  use wish_core::protocol::model_use::{tool::{tool_result_text, tool_result_value}, request::{bedrock_converse, google_generate_content}};
  let projected = json!({"status":"success", "output":{"id":"long-id", "count":2}, "model_value":{"status":"success", "output":{"id":"$WISH_BLOB_ID_0", "count":2}}});
  assert_eq!(tool_result_value(&projected), projected["model_value"]);
  assert_eq!(serde_json::from_str::<serde_json::Value>(&tool_result_text(&projected)).unwrap(), projected["model_value"]);
  for (content, expected) in [(json!({"status":"success", "output":{"path":"local.png"}, "model_text":""}), json!({})), (projected.clone(), projected["model_value"].clone())] {
    let request = Request {
      model: "test".into(), stream: false,
      conversation: vec![user_message("task"), serde_json::from_value(json!({"ToolUse":{"call_id":"call", "name":"view_image", "arguments":{}}})).unwrap(), Message::ToolResult {name:"view_image".into(), call_id:"call".into(), content, metadata:json!(null)}],
      tools:vec![], tool_choice:None, max_output_tokens:Some(1024), reasoning:None, cache:None,
    };
    let bedrock = bedrock_converse::render(&request).unwrap();
    assert_eq!(bedrock["messages"][2]["content"][0]["toolResult"]["content"], json!([{"json":expected}]));
    let google = google_generate_content::render(&request).unwrap();
    assert_eq!(google["contents"][2]["parts"][0]["functionResponse"]["response"], expected);
  }
}
fn codex_catalog_ranking() {
  let page = wish_core::protocol::model_list::codex::parse(&json!({"models": [
    {"slug": "legacy"},
    {"slug": "hidden", "visibility": "hide", "priority": 0},
    {"slug": "z", "priority": 3, "visibility": "list"},
    {"slug": "subscription-only", "supported_in_api": false, "visibility": "list", "priority": 3},
    {"slug": "unlisted", "supported_in_api": true, "visibility": "none"},
    {"slug": "a", "priority": 3},
    {"slug": "first", "priority": 1, "supported_in_api": true},
    {"slug": "last"}
  ]}))
  .unwrap();
  assert_eq!(
    page.models.iter().map(|m| m.id.as_str()).collect::<Vec<_>>(),
    ["first", "z", "subscription-only", "a", "legacy", "last"]
  );
}

fn codex_catalog_capabilities() {
  let levels = ["low", "medium", "high", "xhigh", "max", "ultra"];
  let page = wish_core::protocol::model_list::codex::parse(&json!({"models": [
    {"slug": "model", "context_window": 500000, "default_reasoning_level": "low",
     "supported_reasoning_levels": levels.map(|effort| json!({"effort": effort}))},
    {"slug": "empty", "supported_reasoning_levels": []}, {"slug": "legacy"}
  ]}))
  .unwrap();
  let model = &page.models[0];
  assert_eq!(model.context_window, Some(500000));
  assert_eq!(model.default_reasoning_effort.as_deref(), Some("low"));
  assert_eq!(model.reasoning_efforts.as_ref().unwrap(), &levels);
  assert_eq!(model.supports_reasoning, Some(true));
  assert_eq!(page.models[1].supports_reasoning, Some(false));
  assert_eq!(page.models[2].reasoning_efforts, None);
  assert_eq!(page.models[2].supports_reasoning, None);
}

// One registry drives both execution and discovery; no Python source parsing.
macro_rules! scenarios {
    ($($scenario:ident),* $(,)?) => {
        const SCENARIOS: &[(&str, fn())] = &[$((stringify!($scenario), $scenario)),*];
    };
}
scenarios! {
    responses_phase_history_and_compaction,
    responses_end_turn_and_tools,
    codex_catalog_ranking,
    codex_catalog_capabilities,
    responses_argument_snapshots,
    session_queue_is_consumed_at_boundaries_and_history_survives,
    session_generation_switch_preserves_history_and_new_tail,
    session_suspension_requires_resume_and_preserves_queue,
    dropping_runner_does_not_repeat_active_model_work,
    storage_pages_cache_and_rollback,
    storage_clones_share_worker_and_reopen,
    persisted_session_pages_and_durable_sender,
    session_has_one_owner_and_rejects_active_restart,
    message_metadata_survives_storage,
    stream_events_are_ephemeral_on_limits_timer_and_cancel,
    storage_batch_and_shutdown,
    provider_token_count_contract,
    model_call_statistics_and_timestamps,
    session_uses_auto_tools_without_turn_cap,
    generic_retry_uses_caller_policy,
    upstream_retry_policies_and_progress,
    upstream_retry_live_snapshot,
    deferred_stream_headers_wait_without_replaying,
    session_interrupt_is_scoped_to_current_run,
    executor_continues_output_limits,
    reasoning_only_chat_continuation,
    compaction_counts_trims_and_preserves_structure,
    compaction_grafts_and_keeps_progress,
    compaction_summary_disables_tools,
    compaction_cancellation_and_count_failure,
    persistent_context_rejection_is_bounded,
    parallel_queue_is_not_started_before_admission,
    storage_removal_keeps_unique_positions_and_rollback,
    compaction_boundary_count_is_bounded,
    upstream_compaction_replaces_whole_context,
    upstream_compaction_triggers_and_failures,
    tool_result_projection_preserves_json_and_empty_results,
    multi_turn_history_includes_all_response_messages_and_tool_results,
    partial_stream_failure_is_observable_but_not_accepted_or_retried,
    failed_continuation_preserves_completed_segments,
    malformed_or_truncated_tool_batches_never_execute,
    cancellation_pairs_every_accepted_call_without_starting_remaining_tools,
    parallel_execution_progresses_concurrently_and_records_in_call_order,
    cancellation_wakes_pending_model_and_is_sticky,
    unknown_side_effect_stops_run_and_does_not_replay_tool,
    ordinary_tool_failure_is_returned_to_model,
    actual_client_streams_tools_and_accepts_final_response,
    interrupted_client_retains_text_drops_stream_and_can_resume,
    interrupted_tool_batch_keeps_only_certified_calls_and_never_executes,
    partial_reasoning_requires_completed_proof_and_keeps_usage,
    abnormal_terminal_closure_does_not_certify_tool_or_reasoning,
    open_json_is_not_a_complete_tool_call_and_normal_finish_stays_strict,
    instructions_past_the_leading_run_ride_as_user_input,
    continuation_preserves_pinned_instructions_on_turn_wires,
    anthropic_drops_thinking_resumed_after_text,
    settling_a_crashed_tool_batch_reports_started_tools_unknown,
    cutover_summary_continues_its_output_limit,
    summary_failure_boundaries,
    summary_tool_constraints_on_turn_protocols,
    normal_runs_never_execute_speculative_summaries,
    missing_reply_head_never_replays_a_model_submission,
}
fn main() {
    let argument = std::env::args().nth(1).expect("expected a scenario or --list");
    if argument == "--list" {
        for (name, _) in SCENARIOS { println!("{name}"); }
    } else if argument == "session_kinds" {
        check_session_storage_kinds();
    } else {
        let (_, run) = SCENARIOS.iter().find(|(name, _)| *name == argument)
            .unwrap_or_else(|| panic!("unknown scenario: {argument}"));
        run();
    }
}

struct Wire(std::sync::Mutex<usize>);
struct Body(Option<Vec<u8>>);
impl wish_core::protocol::attempt::ReplyStream for Body {
  fn get_status(&self) -> u16 {
    200
  }
  fn get_retry_after_ms(&self) -> Option<u64> {
    None
  }
  fn get_headers(&self) -> &[(String, String)] {
    &[]
  }
  fn get_limits(&self) -> wish_core::protocol::attempt::Limits {
    Default::default()
  }
  async fn next(&mut self) -> Result<Option<Vec<u8>>, Error> {
    Ok(self.0.take())
  }
}
impl wish_core::protocol::attempt::Transport for Wire {
  type Stream = Body;
  async fn execute(
    &self,
    _: &wish_core::protocol::attempt::Call,
  ) -> Result<wish_core::protocol::attempt::Reply, Error> {
    panic!("agent should use the streaming lane")
  }
  async fn execute_stream(&self, call: &wish_core::protocol::attempt::Call) -> Result<Body, Error> {
    let body: serde_json::Value = serde_json::from_slice(&call.body).unwrap();
    let mut turn = self.0.lock().unwrap();
    *turn += 1;
    let chunk = if *turn == 1 {
      json!({"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"a","type":"function","function":{"name":"test","arguments":"{}"}}]},"finish_reason":"tool_calls"}]})
    } else {
      assert_eq!(*turn, 2);
      let messages = body["messages"].as_array().unwrap();
      assert!(
        messages.iter().any(|message| message["role"] == "tool" && message["tool_call_id"] == "a")
      );
      json!({"choices":[{"index":0,"delta":{"content":"done"},"finish_reason":"stop"}]})
    };
    Ok(Body(Some(format!("data: {chunk}\n\ndata: [DONE]\n\n").into_bytes())))
  }
}
fn actual_client_streams_tools_and_accepts_final_response() {
  block_on(async {
    use wish_core::protocol::{
      endpoint::{AuthScheme, Credentials, Endpoint},
      model_use::ModelUseProtocol,
    };
    let client = wish_core::client::Client::new(
      ModelUseProtocol::OpenAiChat(Default::default()),
      Endpoint::new("https://example.invalid", "/v1/chat/completions", AuthScheme::Bearer(None))
        .unwrap(),
      Wire(std::sync::Mutex::new(0)),
    )
    .with_credentials(Credentials::from_api_key("test"));
    let mut context = context();
    let control = ExecutionControl::new();
    let future =
      run_session(&client, &mut context, &Executor, &control, RunOptions::default(), |_| {});
    fn requires_send<T: Send>(value: T) -> T {
      value
    }
    let outcome = requires_send(future).await;
    assert!(matches!(outcome, RunOutcome::Completed));
    assert!(
      matches!(context.build_request().unwrap().conversation.last(), Some(Message::Assistant { content , .. })
      if matches!(content.first(), Some(wish_core::protocol::ContentBlock::Text { text }) if text == "done"))
    );
  });
}

use std::sync::{
  Arc,
  atomic::{AtomicBool, AtomicUsize, Ordering},
};
use wish_core::protocol::model_use::{
  ModelUseProtocol,
  stream::{PartialContent, ReplayDisposition, StreamDecoder},
};
use wish_core::protocol::{BlockKind, StreamAccumulator};

struct InterruptWire {
  dropped: Arc<AtomicBool>,
  calls: Arc<AtomicUsize>,
}
struct InterruptBody {
  chunk: Option<Vec<u8>>,
  dropped: Arc<AtomicBool>,
}
impl Drop for InterruptBody {
  fn drop(&mut self) {
    self.dropped.store(true, Ordering::SeqCst);
  }
}
impl wish_core::protocol::attempt::ReplyStream for InterruptBody {
  fn get_status(&self) -> u16 {
    200
  }
  fn get_retry_after_ms(&self) -> Option<u64> {
    None
  }
  fn get_headers(&self) -> &[(String, String)] {
    &[]
  }
  fn get_limits(&self) -> wish_core::protocol::attempt::Limits {
    Default::default()
  }
  async fn next(&mut self) -> Result<Option<Vec<u8>>, Error> {
    if self.chunk.is_some() { Ok(self.chunk.take()) } else { std::future::pending().await }
  }
}
impl wish_core::protocol::attempt::Transport for InterruptWire {
  type Stream = InterruptBody;
  async fn execute(
    &self,
    _: &wish_core::protocol::attempt::Call,
  ) -> Result<wish_core::protocol::attempt::Reply, Error> {
    unreachable!()
  }
  async fn execute_stream(
    &self,
    _: &wish_core::protocol::attempt::Call,
  ) -> Result<InterruptBody, Error> {
    self.calls.fetch_add(1, Ordering::SeqCst);
    // One complete frame, followed by an incomplete SSE record that must never be flushed on abort.
    Ok(InterruptBody { chunk: Some(b"data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"kept\"}}]}\n\ndata: {\"choices\":[".to_vec()), dropped: self.dropped.clone() })
  }
}
fn interrupted_client_retains_text_drops_stream_and_can_resume() {
  block_on(async {
    use wish_core::protocol::endpoint::{AuthScheme, Credentials, Endpoint};
    let dropped = Arc::new(AtomicBool::new(false));
    let calls = Arc::new(AtomicUsize::new(0));
    let client = wish_core::client::Client::new(
      ModelUseProtocol::OpenAiChat(Default::default()),
      Endpoint::new("https://example.invalid", "/chat", AuthScheme::Bearer(None)).unwrap(),
      InterruptWire { dropped: dropped.clone(), calls: calls.clone() },
    )
    .with_credentials(Credentials::from_api_key("test"));
    let mut context = context();
    let control = ExecutionControl::new();
    let mut accepted = 0;
    let outcome =
      run_session(&client, &mut context, &Executor, &control, RunOptions::default(), |event| {
        match event {
          SessionEvent::ModelStream(StreamEvent::TextDelta { .. }) => control.cancel(),
          SessionEvent::ResponseAccepted { .. } => accepted += 1,
          _ => {}
        }
      })
      .await;
    assert!(matches!(outcome, RunOutcome::Interrupted));
    assert_eq!(accepted, 0);
    assert!(dropped.load(Ordering::SeqCst));
    assert_eq!(calls.load(Ordering::SeqCst), 1);
    assert!(
      matches!(&context.build_request().unwrap().conversation[0], Message::Assistant { content , .. }
      if matches!(&content[0], wish_core::protocol::ContentBlock::Text { text } if text == "kept"))
    );
    assert_eq!(get_interruption(&context).get_replay_messages().len(), 1);
    assert_eq!(get_interruption(&context).upstream_stop, None);
    assert!(!get_interruption(&context).blocks[0].closed);
    enqueue(&context, Message::User { metadata: Default::default(), content: vec![] });
    context.resume().unwrap();
    let next = Script::new(vec![response(vec![], StopReason::Stop)]);
    assert!(matches!(
      run_session(
        &next,
        &mut context,
        &Executor,
        &ExecutionControl::new(),
        RunOptions::default(),
        |_| {}
      )
      .await,
      RunOutcome::Completed
    ));
    assert_eq!(*next.histories.lock().unwrap(), vec![2]);
    assert!(
      read_all(context.reader().get_events())
        .iter()
        .any(|event| matches!(event, SessionEvent::ResponseInterrupted(_)))
    );
  });
}

struct EventModel(Mutex<Option<Events>>);
impl ModelCaller for EventModel {
  type Stream = Events;
  async fn call(&self, _: &Request) -> Result<CallResponse<Events>, Error> {
    Ok(CallResponse::Stream(self.0.lock().unwrap().take().unwrap()))
  }
}
fn interrupted_tool_batch_keeps_only_certified_calls_and_never_executes() {
  block_on(async {
    let mut decoder = StreamDecoder::AnthropicMessages(
      wish_core::protocol::model_use::stream::anthropic_messages::Decoder::new(),
    );
    let frames = [
      json!({"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"a","name":"test","input":{}}}),
      json!({"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{}"}}),
      json!({"type":"content_block_stop","index":0}),
      json!({"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"b","name":"test","input":{}}}),
      json!({"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{}"}}),
    ];
    let mut events = VecDeque::new();
    for frame in frames {
      events.extend(decoder.feed(None, &frame.to_string()).unwrap().into_iter().map(Ok));
    }
    let model = EventModel(Mutex::new(Some(Events {
      events,
      pending: true,
      protocol: Some(ModelUseProtocol::AnthropicMessages(Default::default())),
    })));
    let mut context = context();
    let control = ExecutionControl::new();
    let mut started = 0;
    let outcome =
      run_session(&model, &mut context, &Executor, &control, RunOptions::default(), |event| {
        match event {
          SessionEvent::ModelStream(StreamEvent::ToolUseDelta { index: 1, arguments, .. })
            if !arguments.is_empty() =>
          {
            control.cancel()
          }
          SessionEvent::ToolStarted(_) => started += 1,
          _ => {}
        }
      })
      .await;
    assert!(matches!(outcome, RunOutcome::Interrupted));
    assert_eq!(started, 0);
    assert_eq!(context.build_request().unwrap().conversation.len(), 2);
    assert!(
      matches!(&context.build_request().unwrap().conversation[0], Message::ToolUse { call_id, .. } if call_id == "a")
    );
    assert!(
      matches!(&context.build_request().unwrap().conversation[1], Message::ToolResult { call_id, content, .. } if call_id == "a" && content["status"] == "cancelled")
    );
    assert_eq!(get_interruption(&context).blocks[1].replay, ReplayDisposition::Incomplete);
  });
}

fn partial_reasoning_requires_completed_proof_and_keeps_usage() {
  let protocol = ModelUseProtocol::AnthropicMessages(Default::default());
  let mut decoder = StreamDecoder::AnthropicMessages(
    wish_core::protocol::model_use::stream::anthropic_messages::Decoder::new(),
  );
  let mut acc = StreamAccumulator::for_protocol(protocol);
  for frame in [
    json!({"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}),
    json!({"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"completed thought"}}),
    json!({"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"complete-proof"}}),
    json!({"type":"content_block_stop","index":0}),
    json!({"type":"content_block_start","index":1,"content_block":{"type":"thinking","thinking":""}}),
    json!({"type":"content_block_delta","index":1,"delta":{"type":"thinking_delta","thinking":"partial thought"}}),
    json!({"type":"content_block_delta","index":1,"delta":{"type":"signature_delta","signature":"partial-proof"}}),
  ] {
    for event in decoder.feed(None, &frame.to_string()).unwrap() {
      acc.feed(event).unwrap();
    }
  }
  acc.feed(StreamEvent::Usage(Usage { output_tokens: Some(17), ..Default::default() })).unwrap();
  let partial =
    acc.interrupt(wish_core::protocol::model_use::stream::ToolExecutionState::NotStarted);
  assert_eq!(partial.usage.output_tokens, Some(17));
  assert_eq!(partial.usage.input_tokens, None);
  assert_eq!(partial.get_replay_messages().len(), 1);
  assert_eq!(partial.blocks[0].replay, ReplayDisposition::Replayable);
  assert_eq!(partial.blocks[1].replay, ReplayDisposition::Incomplete);
  assert!(
    matches!(&partial.blocks[1].content, PartialContent::Message(Message::Reasoning { plaintext, display, signature, .. }) if Message::reasoning_display(plaintext, display) == "partial thought" && signature == "partial-proof")
  );
}

fn abnormal_terminal_closure_does_not_certify_tool_or_reasoning() {
  let mut decoder = StreamDecoder::OpenAiChat(
    wish_core::protocol::model_use::stream::openai_chat::Decoder::new(Default::default()),
  );
  let mut acc = StreamAccumulator::for_protocol(ModelUseProtocol::OpenAiChat(Default::default()));
  let frame = json!({"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"a","function":{"name":"test","arguments":"{}"}}]},"finish_reason":"length"}]}).to_string();
  for frame in [frame.as_str(), "[DONE]"] {
    for event in decoder.feed(None, frame).unwrap() {
      acc.feed(event).unwrap();
    }
  }
  let partial =
    acc.interrupt(wish_core::protocol::model_use::stream::ToolExecutionState::NotStarted);
  assert_eq!(partial.upstream_stop, Some(StopReason::MaxOutputLengthExceeded));
  assert!(partial.blocks[0].closed);
  assert_eq!(partial.blocks[0].replay, ReplayDisposition::Incomplete);
  assert!(partial.get_replay_messages().is_empty());
}

fn open_json_is_not_a_complete_tool_call_and_normal_finish_stays_strict() {
  let mut acc = StreamAccumulator::new();
  acc.feed(StreamEvent::BlockStart { index: 0, kind: BlockKind::ToolUse }).unwrap();
  acc
    .feed(StreamEvent::ToolUseDelta {
      index: 0,
      call_id: Some("a".into()),
      name: Some("test".into()),
      arguments: "{}".into(),
    })
    .unwrap();
  assert!(
    acc
      .interrupt(wish_core::protocol::model_use::stream::ToolExecutionState::NotStarted)
      .get_replay_messages()
      .is_empty()
  );
  let mut acc = StreamAccumulator::new();
  acc.feed(StreamEvent::BlockStart { index: 0, kind: BlockKind::Text }).unwrap();
  acc.feed(StreamEvent::TextDelta { index: 0, delta: "prefix".into() }).unwrap();
  assert!(acc.finish().is_err());
}

fn user_message(text: &str) -> Message {
  Message::User {
    metadata: Default::default(),
    content: vec![wish_core::protocol::ContentBlock::Text { text: text.into() }],
  }
}
fn session_queue_is_consumed_at_boundaries_and_history_survives() {
  block_on(async {
    let mut session = Session::new(SessionConfig::new("test")).unwrap();
    session.set_metadata(json!([null, 12, "anything"])).unwrap();
    let input = enqueue(&session, user_message("first"));
    assert!(session.build_request().unwrap().conversation.is_empty());
    assert_eq!(
      session.reader().get_message_queue().get(session.get_queue_head()).unwrap().as_deref(),
      Some(&input)
    );
    assert!(matches!(
      session.prepare_standby_generation(vec![input]),
      Err(SessionError::PendingInput(_))
    ));
    let sender = session.create_sender();
    let model = Script::new(vec![
      response(
        vec![Message::Assistant { phase: None, metadata: Default::default(), content: vec![] }],
        StopReason::Stop,
      ),
      response(
        vec![Message::Assistant { phase: None, metadata: Default::default(), content: vec![] }],
        StopReason::Stop,
      ),
    ]);
    let mut sent = false;
    let outcome = wish_core::executor::run(
      &model,
      &mut session,
      &Executor,
      &ExecutionControl::new(),
      |event| {
        if matches!(event, SessionEvent::TurnStarted { turn: 1 }) && !sent {
          sender.enqueue_message(user_message("during model call")).unwrap();
          sent = true;
        }
      },
    )
    .await
    .unwrap();
    assert!(matches!(outcome, RunOutcome::Completed));
    assert!(matches!(session.get_state(), SessionState::Idle));
    assert_eq!(*model.histories.lock().unwrap(), [1, 3]);
    assert_eq!(session.build_request().unwrap().conversation.len(), 4);
    assert_eq!(session.reader().get_message_queue().len().unwrap(), session.get_queue_head());
    assert_eq!(session.get_metadata(), &json!([null, 12, "anything"]));
    let messages: Vec<_> = read_all(session.reader().get_history())
      .iter()
      .filter_map(|record| match record.item {
        HistoryItem::Message(id) => Some(id),
        _ => None,
      })
      .collect();
    assert_eq!(messages, active_entries(&session));
    assert!(
      read_all(session.reader().get_history())
        .iter()
        .enumerate()
        .all(|(index, record)| index as u64 == record.sequence)
    );
  });
}
fn session_generation_switch_preserves_history_and_new_tail() {
  block_on(async {
    let mut session = Session::new(SessionConfig::new("test")).unwrap();
    let input = enqueue(&session, user_message("original"));
    let model = Script::new(vec![response(
      vec![Message::Assistant { phase: None, metadata: Default::default(), content: vec![] }],
      StopReason::Stop,
    )]);
    wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
      .await
      .unwrap();
    let previous = session.get_active_generation().unwrap().clone();
    let summary = context_entry(&mut session, user_message("summary"));
    let prefix_len = active_entries(&session).len();
    session.prepare_standby_generation(vec![summary]).unwrap();
    enqueue(&session, user_message("new input"));
    let model = Script::new(vec![response(
      vec![Message::Assistant { phase: None, metadata: Default::default(), content: vec![] }],
      StopReason::Stop,
    )]);
    wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
      .await
      .unwrap();
    let old_entries = active_entries(&session).clone();
    let history_len = session.reader().get_history().len().unwrap();
    session.activate_standby_generation().unwrap();
    assert_eq!(
      active_entries(&session),
      [vec![summary], old_entries[prefix_len..].to_vec()].concat()
    );
    let previous_entries = session.reader().get_generation_entry_ids(previous.id).unwrap();
    assert_eq!(read_all(previous_entries), old_entries);
    assert_eq!(
      session.reader().get_generations().get(previous.id.0 as u64).unwrap().unwrap().status,
      GenerationStatus::Sealed
    );
    assert!(session.reader().get_entry(input).unwrap().is_some());
    assert_eq!(session.reader().get_history().len().unwrap(), history_len + 1);
    assert!(matches!(session.activate_standby_generation(), Err(SessionError::StaleGeneration)));
    let result = Message::ToolResult {
      metadata: Default::default(),
      call_id: "unpaired".into(),
      name: "test".into(),
      content: json!({}),
    };
    let pair = vec![(call("unpaired"), EntryOrigin::Context), (result, EntryOrigin::Context)];
    session.import_history(pair).unwrap();
    // The call alone, without its result.
    let incomplete = EntryId(session.reader().get_entries().len().unwrap() as usize - 2);
    assert!(matches!(
      session.prepare_standby_generation(vec![incomplete]),
      Err(SessionError::UnpairedTools)
    ));
    assert!(matches!(
      session.prepare_standby_generation(vec![EntryId(usize::MAX)]),
      Err(SessionError::InvalidEntry(_))
    ));
  });
}
fn session_suspension_requires_resume_and_preserves_queue() {
  block_on(async {
    let config = SessionConfig::new("test");
    let mut session = Session::new(config).unwrap();
    enqueue(&session, user_message("pending"));
    let model = Script::new(vec![response(vec![], StopReason::Stop)]);
    let control = ExecutionControl::new();
    control.cancel();
    let result =
      wish_core::executor::run(&model, &mut session, &Executor, &control, |_| {}).await.unwrap();
    assert!(matches!(result, RunOutcome::Interrupted));
    assert!(model.histories.lock().unwrap().is_empty());
    assert_eq!(session.reader().get_message_queue().len().unwrap(), 1);
    assert!(session.build_request().unwrap().conversation.is_empty());
    assert!(matches!(
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .await,
      Err(SessionError::Suspended)
    ));
    enqueue(&session, user_message("also pending"));
    session.resume().unwrap();
    let result =
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .await
        .unwrap();
    assert!(matches!(result, RunOutcome::Completed));
    assert_eq!(*model.histories.lock().unwrap(), [2]);
  });
}
fn dropping_runner_does_not_repeat_active_model_work() {
  block_on(async {
    use futures_util::FutureExt;
    let model = EventModel(Mutex::new(Some(Events {
      events: VecDeque::new(),
      pending: true,
      protocol: None,
    })));
    let mut session = Session::new(SessionConfig::new("test")).unwrap();
    enqueue(&session, user_message("start"));
    assert!(
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .now_or_never()
        .is_none()
    );
    assert!(matches!(session.get_state(), SessionState::CallingModel { .. }));
    assert!(matches!(session.resume(), Err(SessionError::Busy)));
    assert!(matches!(
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .await,
      Err(SessionError::Busy)
    ));
  });
}

fn storage_pages_cache_and_rollback() {
  use wish_core::storage::{ListId, Storage, StorageError, StorageOptions};
  let storage = Storage::open_in_memory(StorageOptions::default()).unwrap();
  let id = ListId("numbers".into());
  let target = id.clone();
  storage
    .transaction(move |tx| -> Result<(), StorageError> {
      tx.create_list::<u64>(&target)?;
      for n in 0u64..400 {
        tx.append_item(&target, &n)?;
      }
      Ok(())
    })
    .unwrap();
  let list = storage.open_list::<u64>(&id);
  assert_eq!(list.len().unwrap(), 400);
  assert_eq!(*list.get(5).unwrap().unwrap(), 5);
  assert_eq!(
    list.read_page(120, 20).unwrap().items.iter().map(|n| **n).collect::<Vec<_>>(),
    (120..140).collect::<Vec<_>>()
  );
  assert_eq!(
    list.read_page(0, 300).unwrap().items.iter().map(|n| **n).collect::<Vec<_>>(),
    (0..300).collect::<Vec<_>>()
  );
  assert_eq!(list.read_all().unwrap().len(), 400);
  assert!(matches!(storage.open_list::<String>(&id).get(0), Err(StorageError::TypeMismatch(_))));
  let target = id.clone();
  let aborted: Result<(), StorageError> = storage.transaction(move |tx| {
    tx.set_item(&target, 5, &999u64)?;
    tx.append_item(&target, &400u64)?;
    assert_eq!(*tx.get_item::<u64>(&target, 5)?.unwrap(), 999);
    assert_eq!(*tx.read_page::<u64>(&target, 0, 10)?.items[5], 999);
    Err(StorageError::InvalidRange)
  });
  assert!(aborted.is_err());
  assert_eq!(list.len().unwrap(), 400);
  assert_eq!(*list.get(5).unwrap().unwrap(), 5);
  assert_eq!(*list.read_page(0, 10).unwrap().items[5], 5);
  let target = id.clone();
  storage.transaction(move |tx| tx.set_item(&target, 5, &55u64)).unwrap();
  assert_eq!(*list.read_page(0, 10).unwrap().items[5], 55);
  storage.transaction(|tx| tx.create_object("settings", &json!({"n":1}))).unwrap();
  storage.transaction(|tx| tx.save_object("settings", &json!({"n":2}))).unwrap();
  let owner = storage.transaction(|_| Ok::<_, StorageError>(std::thread::current().id())).unwrap();
  assert_ne!(owner, std::thread::current().id());
  let nested = storage.clone();
  let rejected: Result<(), StorageError> =
    storage.transaction(move |_| nested.transaction(|_| Ok(())));
  assert!(matches!(rejected, Err(StorageError::NestedOperation)));
  storage.transaction(|tx| tx.create_object("counter", &0u64)).unwrap();
  let callers: Vec<_> = (0..4)
    .map(|_| {
      let storage = storage.clone();
      std::thread::spawn(move || {
        assert_eq!(
          storage.transaction(|_| Ok::<_, StorageError>(std::thread::current().id())).unwrap(),
          owner
        );
        for _ in 0..25 {
          storage
            .transaction(|tx| -> Result<(), StorageError> {
              let value = tx.load_object::<u64>("counter")?;
              tx.save_object("counter", &(*value + 1))
            })
            .unwrap();
        }
      })
    })
    .collect();
  for caller in callers {
    caller.join().unwrap();
  }
  assert_eq!(*storage.transaction(|tx| tx.load_object::<u64>("counter")).unwrap(), 100);
  let settings = storage.transaction(|tx| tx.load_object::<serde_json::Value>("settings"));
  assert_eq!(settings.unwrap()["n"], 2);
  assert_eq!(*list.read_page(399, 1).unwrap().items[0], 399);
}

fn temporary_database(label: &str) -> std::path::PathBuf {
  let directory = std::env::temp_dir().join(format!(
    "wish-core-storage-{}-{}-{label}",
    std::process::id(),
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos()
  ));
  std::fs::create_dir(&directory).unwrap();
  directory.join("data.sqlite")
}
fn storage_clones_share_worker_and_reopen() {
  use wish_core::storage::{ListId, Storage, StorageError, StorageOptions};
  let path = temporary_database("cache");
  let id = ListId("numbers".into());
  let load = |storage: &Storage| -> String {
    storage.transaction(|tx| tx.load_object::<String>("object")).unwrap().as_ref().clone()
  };
  {
    let first = Storage::open(&path, StorageOptions::default()).unwrap();
    let target = id.clone();
    first
      .transaction(move |tx| -> Result<(), StorageError> {
        tx.create_list::<u64>(&target)?;
        tx.append_item(&target, &10u64)?;
        tx.create_object("object", &String::from("before"))
      })
      .unwrap();
    let list = first.open_list::<u64>(&id);
    assert_eq!(load(&first), "before");
    assert_eq!(*list.get(0).unwrap().unwrap(), 10);
    assert_eq!(list.read_page(0, 128).unwrap().items.len(), 1);
    let second = first.clone();
    let target = id.clone();
    second
      .transaction(move |tx| -> Result<(), StorageError> {
        tx.set_item(&target, 0, &99u64)?;
        tx.append_item(&target, &100u64)?;
        tx.save_object("object", &String::from("after"))
      })
      .unwrap();
    assert_eq!(*list.get(0).unwrap().unwrap(), 99);
    assert_eq!(
      list.read_page(0, 128).unwrap().items.iter().map(|n| **n).collect::<Vec<_>>(),
      [99, 100]
    );
    assert_eq!(load(&first), "after");
  }
  let reopened = Storage::open(&path, StorageOptions::default()).unwrap();
  assert_eq!(load(&reopened), "after");
  drop(reopened);
  std::fs::remove_dir_all(path.parent().unwrap()).unwrap();
}
fn persisted_session_pages_and_durable_sender() {
  use wish_core::storage::{Storage, StorageOptions};
  block_on(async {
    let path = temporary_database("session");
    {
      let storage = Storage::open(&path, StorageOptions::default()).unwrap();
      let mut session =
        Session::create(storage.clone(), "long", SessionConfig::new("test")).unwrap();
      session.set_metadata(json!([1,null,{"nested":true}])).unwrap();
      let sender = session.create_sender();
      drop(session);
      for n in 0..270 {
        sender.enqueue_message(user_message(&format!("input {n}"))).unwrap();
      }
      drop(sender);
    }
    {
      let storage = Storage::open(&path, StorageOptions::default()).unwrap();
      let mut session = Session::load(storage.clone(), "long").unwrap();
      assert_eq!(session.reader().get_message_queue().len().unwrap(), 270);
      assert_eq!(session.reader().get_entries().len().unwrap(), 270);
      assert!(session.build_request().unwrap().conversation.is_empty());
      let model = Script::new(vec![response(
        vec![Message::Assistant { phase: None, metadata: Default::default(), content: vec![] }],
        StopReason::Stop,
      )]);
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .await
        .unwrap();
      assert_eq!(*model.histories.lock().unwrap(), [270]);
      assert_eq!(session.get_queue_head(), 270);
      assert_eq!(session.get_metadata(), &json!([1,null,{"nested":true}]));
      let active = session.get_active_generation().unwrap();
      let refs = session.reader().get_generation_entry_ids(active.id).unwrap();
      assert_eq!(refs.len().unwrap(), 271);
      assert_eq!(refs.read_page(125, 10).unwrap().items.len(), 10);
      assert!(session.reader().get_history().len().unwrap() > 540);
      // The summary joins the active context, which it then replaces.
      let summary = context_entry(&mut session, user_message("summary"));
      let history_count = session.reader().get_history().len().unwrap();
      assert!(session.prepare_standby_generation([summary, EntryId(usize::MAX)]).is_err());
      assert_eq!(session.reader().get_history().len().unwrap(), history_count);
      session.prepare_standby_generation([summary]).unwrap();
      session.activate_standby_generation().unwrap();
      assert_eq!(active_entries(&session), [summary]);
      assert_eq!(session.reader().get_generation_entry_ids(active.id).unwrap().len().unwrap(), 272);
    }
    {
      let storage = Storage::open(&path, StorageOptions::default()).unwrap();
      let session = Session::load(storage, "long").unwrap();
      assert_eq!(session.build_request().unwrap().conversation.len(), 1);
      assert_eq!(session.reader().get_entries().len().unwrap(), 272);
      assert_eq!(session.reader().get_generations().len().unwrap(), 3);
      assert!(matches!(session.get_state(), SessionState::Idle));
    }
    std::fs::remove_dir_all(path.parent().unwrap()).unwrap();
  });
}
fn session_has_one_owner_and_rejects_active_restart() {
  use wish_core::storage::{Storage, StorageError, StorageOptions};
  block_on(async {
    let storage = Storage::open_in_memory(StorageOptions::default()).unwrap();
    let mut session =
      Session::create(storage.clone(), "shared", SessionConfig::new("test")).unwrap();
    assert!(matches!(
      Session::load(storage.clone(), "shared"),
      Err(SessionError::Storage(StorageError::AlreadyOpen(_)))
    ));
    session.set_metadata(json!("new")).unwrap();
    enqueue(&session, user_message("start"));
    let model = EventModel(Mutex::new(Some(Events {
      events: VecDeque::new(),
      pending: true,
      protocol: None,
    })));
    use futures_util::FutureExt;
    assert!(
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .now_or_never()
        .is_none()
    );
    drop(session);
    let mut reopened = Session::load(storage, "shared").unwrap();
    assert!(matches!(reopened.get_state(), SessionState::CallingModel { .. }));
    assert!(matches!(
      wish_core::executor::run(&model, &mut reopened, &Executor, &ExecutionControl::new(), |_| {})
        .await,
      Err(SessionError::Busy)
    ));
  });
}

fn message_metadata_survives_storage() {
  use wish_core::protocol::model_use::request::openai_chat::{ChatCompletionApiCompatMode, render};
  use wish_core::storage::{Storage, StorageOptions};
  let without_metadata = [
    json!({"System":{"content":[]}}),
    json!({"Developer":{"content":[]}}),
    json!({"User":{"content":[]}}),
    json!({"Assistant":{"content":[]}}),
    json!({"Reasoning":{"plaintext":"","display":"","signature":"","ciphertext":""}}),
    json!({"ToolUse":{"call_id":"a","name":"test","arguments":{}}}),
    json!({"ToolResult":{"call_id":"a","name":"test","content":null}}),
    json!({"UpstreamCompaction":{"id":null,"encrypted_content":"opaque"}}),
  ];
  for value in without_metadata {
    let mut message: Message = serde_json::from_value(value.clone()).unwrap();
    assert!(message.get_metadata().is_null());
    assert_eq!(serde_json::to_value(&message).unwrap(), value);
    for metadata in
      [json!({"source":"app"}), json!([1, null, true]), json!("tag"), json!(42), json!(false)]
    {
      message.set_metadata(metadata.clone());
      let decoded: Message =
        serde_json::from_value(serde_json::to_value(&message).unwrap()).unwrap();
      assert_eq!(decoded.get_metadata(), &metadata);
    }
    message.set_metadata(serde_json::Value::Null);
    assert_eq!(serde_json::to_value(&message).unwrap(), value);
  }
  block_on(async {
    let path = temporary_database("message-metadata");
    let metadata = json!({"source":"app", "attachment_ids":["x"], "nested":{"enabled":true}});
    let entry;
    {
      let storage = Storage::open(&path, StorageOptions::default()).unwrap();
      let mut session = Session::create(storage, "metadata", SessionConfig::new("test")).unwrap();
      let mut message = user_message("hello");
      message.set_metadata(metadata.clone());
      entry = session.create_sender().enqueue_message(message).unwrap();
      let mut reply = Message::Assistant { phase: None, content: vec![], metadata: metadata.clone() };
      reply.set_metadata(json!(["reply", 7]));
      let model = Script::new(vec![response(vec![reply], StopReason::Stop)]);
      let mut config = session.get_config().clone();
      config.stream = false;
      session.set_config(config).unwrap();
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .await
        .unwrap();
    }
    {
      let storage = Storage::open(&path, StorageOptions::default()).unwrap();
      let mut session = Session::load(storage, "metadata").unwrap();
      let stored = session.reader().get_entry(entry).unwrap().unwrap();
      assert_eq!(stored.message.get_metadata(), &metadata);
      let mut request = session.build_request().unwrap();
      assert_eq!(request.conversation[0].get_metadata(), &metadata);
      assert_eq!(request.conversation[1].get_metadata(), &json!(["reply", 7]));
      let rendered = render(&request, ChatCompletionApiCompatMode::Official).unwrap();
      for message in &mut request.conversation {
        message.set_metadata(serde_json::Value::Null);
      }
      assert_eq!(rendered, render(&request, ChatCompletionApiCompatMode::Official).unwrap());
      session.prepare_standby_generation([entry]).unwrap();
      session.activate_standby_generation().unwrap();
      assert_eq!(session.build_request().unwrap().conversation[0].get_metadata(), &metadata);
    }
    std::fs::remove_dir_all(path.parent().unwrap()).unwrap();
  });
}

fn storage_batch_and_shutdown() {
  use wish_core::storage::{ListId, Storage, StorageError, StorageOptions};
  let path = temporary_database("shutdown");
  let storage = Storage::open(&path, StorageOptions::default()).unwrap();
  let id = ListId("batch".into());
  let target = id.clone();
  let starts = storage
    .transaction(move |tx| -> Result<_, StorageError> {
      tx.create_list::<u64>(&target)?;
      let empty = tx.append_items::<u64>(&target, &[])?;
      Ok((empty, tx.append_items(&target, &(0..270).collect::<Vec<u64>>())?))
    })
    .unwrap();
  assert_eq!(starts, (0, 0));
  let list = storage.open_list::<u64>(&id);
  assert_eq!(
    list.read_page(125, 10).unwrap().items.iter().map(|x| **x).collect::<Vec<_>>(),
    (125..135).collect::<Vec<_>>()
  );
  let target = id.clone();
  let result: Result<(), StorageError> = storage.transaction(move |tx| {
    tx.append_items(&target, &[900u64, 901])?;
    Err(StorageError::InvalidRange)
  });
  assert!(result.is_err());
  assert_eq!(list.len().unwrap(), 270);
  let clone = storage.clone();
  storage.shutdown().unwrap();
  assert!(matches!(clone.transaction(|_| Ok::<_, StorageError>(())), Err(StorageError::Closed)));
  assert!(matches!(list.len(), Err(StorageError::Closed)));
  let reopened = Storage::open(&path, StorageOptions::default()).unwrap();
  let list = reopened.open_list::<u64>(&id);
  assert_eq!(list.len().unwrap(), 270);
  assert_eq!(*list.get(269).unwrap().unwrap(), 269);
  reopened.shutdown().unwrap();
  std::fs::remove_dir_all(path.parent().unwrap()).unwrap();
}

fn stream_events_are_ephemeral_on_limits_timer_and_cancel() {
  block_on(async {
    for large in [false, true] {
      let mut session = context();
      let stored = session.reader().get_events();
      let control = ExecutionControl::new();
      let total = if large { 3 } else { 70 };
      let mut events =
        VecDeque::from([Ok(StreamEvent::BlockStart { index: 0, kind: BlockKind::Text })]);
      for index in 1..total {
        events.push_back(Ok(StreamEvent::TextDelta {
          index: 0,
          delta: if large && index == 1 { "x".repeat(300 * 1024) } else { "x".into() },
        }));
      }
      let model = EventModel(Mutex::new(Some(Events { events, pending: true, protocol: None })));
      let mut delivered = 0;
      let outcome = wish_core::executor::run(&model, &mut session, &Executor, &control, |event| {
        if matches!(event, SessionEvent::ModelStream(_)) {
          delivered += 1;
          if delivered == 1 || delivered == 2 {
            assert_eq!(
              read_all(stored.clone())
                .iter()
                .filter(|e| matches!(e, SessionEvent::ModelStream(_)))
                .count(),
              0
            );
          }
          if delivered == total {
            let count = read_all(stored.clone())
              .iter()
              .filter(|e| matches!(e, SessionEvent::ModelStream(_)))
              .count();
            assert_eq!(count, 0);
            control.cancel();
          }
        }
      })
      .await
      .unwrap();
      assert!(matches!(outcome, RunOutcome::Interrupted));
      assert_eq!(delivered, total);
      assert_eq!(
        read_all(stored).iter().filter(|e| matches!(e, SessionEvent::ModelStream(_))).count(),
        0
      );
    }
    let mut session = context();
    let stored = session.reader().get_events();
    let control = ExecutionControl::new();
    let model = EventModel(Mutex::new(Some(Events {
      events: VecDeque::from([
        Ok(StreamEvent::BlockStart { index: 0, kind: BlockKind::Text }),
        Ok(StreamEvent::TextDelta { index: 0, delta: "waiting".into() }),
      ]),
      pending: true,
      protocol: None,
    })));
    let runner = wish_core::executor::run(&model, &mut session, &Executor, &control, |_| {});
    let monitor = async {
      tokio::time::sleep(std::time::Duration::from_millis(250)).await;
      assert_eq!(
        read_all(stored).iter().filter(|e| matches!(e, SessionEvent::ModelStream(_))).count(),
        0
      );
      control.cancel();
    };
    let (result, ()) = futures_util::future::join(runner, monitor).await;
    assert!(matches!(result.unwrap(), RunOutcome::Interrupted));
  });
}

struct CountWire {
  path: &'static str,
  body: serde_json::Value,
  reply: serde_json::Value,
  calls: Arc<AtomicUsize>,
}
impl wish_core::protocol::attempt::Transport for CountWire {
  type Stream = Body;
  async fn execute(
    &self,
    call: &wish_core::protocol::attempt::Call,
  ) -> Result<wish_core::protocol::attempt::Reply, Error> {
    self.calls.fetch_add(1, Ordering::SeqCst);
    assert_eq!(call.url, format!("https://example.invalid{}", self.path));
    assert_eq!(call.method, wish_core::protocol::attempt::Method::Post);
    assert!(
      call.headers.iter().any(|(key, value)| key == "authorization" && value == "Bearer secret")
    );
    assert_eq!(serde_json::from_slice::<serde_json::Value>(&call.body).unwrap(), self.body);
    Ok(wish_core::protocol::attempt::Reply {
      status: 200,
      headers: vec![],
      body: serde_json::to_vec(&self.reply).unwrap(),
    })
  }
  async fn execute_stream(&self, _: &wish_core::protocol::attempt::Call) -> Result<Body, Error> {
    panic!("counting never streams")
  }
}
fn provider_token_count_contract() {
  use wish_core::protocol::{
    ContentBlock, ReasoningConfig, TokenCountProtocol as Count,
    endpoint::{AuthScheme, Credentials, Endpoint},
    token_count::{request::render, response::decode},
  };
  block_on(async {
    let mut request = context().build_request().unwrap();
    request.conversation = vec![
      Message::System {
        metadata: json!({"private":true}),
        content: vec![ContentBlock::Text { text: "Be precise".into() }],
      },
      Message::User {
        metadata: json!(["private"]),
        content: vec![
          ContentBlock::Text { text: "hello".into() },
          ContentBlock::Image { mime_type: "image/png".into(), data_base64: "AAAA".into() },
        ],
      },
    ];
    request.reasoning = Some(ReasoningConfig { effort: Some("high".into()), ..Default::default() });
    for (protocol, model_use, path, target, reply) in [
      (
        Count::OpenAiResponses,
        ModelUseProtocol::OpenAiResponses(Default::default()),
        "/v1/responses",
        "/v1/responses/input_tokens",
        json!({"object":"response.input_tokens","input_tokens":42}),
      ),
      (
        Count::AnthropicMessages,
        ModelUseProtocol::AnthropicMessages(Default::default()),
        "/v1/messages",
        "/v1/messages/count_tokens",
        json!({"input_tokens":42}),
      ),
      (
        Count::GoogleGenerateContent,
        ModelUseProtocol::GoogleGenerateContent,
        "/v1beta/models/{model}:generateContent",
        "/v1beta/models/test:countTokens",
        json!({"totalTokens":42,"cachedContentTokenCount":5}),
      ),
    ] {
      let body = render(protocol, model_use, &request).unwrap();
      assert!(!body.to_string().contains("private"));
      assert!(body.get("stream").is_none());
      assert!(body.get("max_tokens").is_none());
      assert!(body.get("max_output_tokens").is_none());
      match protocol {
        Count::OpenAiResponses => {
          assert!(body["input"].is_array());
          assert!(body["tools"].is_array());
          assert_eq!(body["reasoning"]["effort"], "high");
          assert!(body.get("store").is_none());
          assert!(body.get("include").is_none());
        }
        Count::AnthropicMessages => {
          assert_eq!(body["system"], "Be precise");
          assert!(body["tools"].is_array());
          assert!(body["thinking"].is_object());
        }
        Count::GoogleGenerateContent => {
          assert_eq!(body["generateContentRequest"]["model"], "models/test");
          assert!(body["generateContentRequest"]["systemInstruction"].is_object());
          assert!(body["generateContentRequest"]["tools"].is_array());
          assert!(body.get("contents").is_none());
        }
      }
      let mut buffered = request.clone();
      buffered.stream = false;
      assert_eq!(body, render(protocol, model_use, &buffered).unwrap());
      let calls = Arc::new(AtomicUsize::new(0));
      let client = wish_core::client::Client::new(
        model_use,
        Endpoint::new("https://example.invalid", path, AuthScheme::Bearer(None)).unwrap(),
        CountWire { path: target, body, reply, calls: calls.clone() },
      )
      .with_credentials(Credentials::from_api_key("secret"));
      assert!(matches!(client.count_tokens(&request).await, Err(Error::Unsupported { .. })));
      assert_eq!(calls.load(Ordering::SeqCst), 0);
      let client = client.with_token_count(protocol).unwrap();
      assert_eq!(client.get_token_count_protocol(), Some(protocol));
      let counted = client.count_tokens(&request).await.unwrap();
      assert_eq!(counted.input_tokens, 42);
      assert_eq!(
        counted.cached_input_tokens,
        if protocol == Count::GoogleGenerateContent { Some(5) } else { None }
      );
      assert_eq!(calls.load(Ordering::SeqCst), 1);
      let field =
        if protocol == Count::GoogleGenerateContent { "totalTokens" } else { "input_tokens" };
      for bad in
        [json!({}), json!({field:-1}), json!({field:1.5}), json!({field:"42"}), json!({field:null})]
      {
        assert!(matches!(decode(protocol, &bad), Err(Error::Malformed(_))));
      }
      assert_eq!(decode(protocol, &json!({field:0})).unwrap().input_tokens, 0);
    }
    assert!(
      Count::OpenAiResponses
        .validate_model_use(ModelUseProtocol::OpenAiChat(Default::default()))
        .is_err()
    );
    assert!(
      Count::GoogleGenerateContent
        .validate_model_use(ModelUseProtocol::GoogleVertexGenerateContent)
        .is_err()
    );
    use wish_core::protocol::model_use::request::openai_responses::{
      ResponsesApiMode, ResponsesDeployment,
    };
    assert!(
      Count::OpenAiResponses
        .validate_model_use(ModelUseProtocol::OpenAiResponses(ResponsesApiMode {
          deployment: ResponsesDeployment::Codex,
          ..Default::default()
        }))
        .is_err()
    );
  });
}

fn model_call_statistics_and_timestamps() {
  use wish_core::session::statistics::{ModelCallId, ModelCallStatus};
  use wish_core::storage::{Storage, StorageOptions};
  use wish_core::utils::time::Timestamp;
  block_on(async {
    for mode in ["complete", "interrupt", "fail"] {
      let mut session = context();
      let mut events = VecDeque::from([
        Ok(StreamEvent::BlockStart { index: 0, kind: BlockKind::Text }),
        Ok(StreamEvent::TextDelta { index: 0, delta: "hello".into() }),
        Ok(StreamEvent::Usage(Usage { input_tokens: Some(10), ..Default::default() })),
        Ok(StreamEvent::Usage(Usage {
          input_tokens: Some(20),
          output_tokens: Some(3),
          ..Default::default()
        })),
      ]);
      if mode == "complete" {
        events.push_back(Ok(StreamEvent::BlockEnd { index: 0 }));
        events.push_back(Ok(StreamEvent::Stop(StopReason::Stop)));
      } else if mode == "fail" {
        events.push_back(Err(Error::Malformed("failed stream".into())));
      }
      let model = EventModel(Mutex::new(Some(Events {
        events,
        pending: mode == "interrupt",
        protocol: None,
      })));
      let control = ExecutionControl::new();
      let before = Timestamp::now();
      wish_core::executor::run(&model,&mut session,&Executor,&control,|event| {
        if mode=="interrupt" && matches!(event,SessionEvent::ModelStream(StreamEvent::Usage(usage)) if usage.input_tokens==Some(20)) {control.cancel();}
      }).await.unwrap();
      let calls = read_all(session.reader().get_model_calls());
      assert_eq!(calls.len(), 1);
      let call = &calls[0];
      assert_eq!(call.id, ModelCallId(0));
      assert_eq!(call.usage.input_tokens, Some(20));
      assert_eq!(call.usage.output_tokens, Some(3));
      assert_eq!(call.usage.reasoning_tokens, None);
      assert!(call.started_at >= before);
      assert!(call.first_event_at.is_some());
      assert!(call.finished_at.is_some());
      assert!(call.elapsed_ms.is_some());
      assert_eq!(
        call.status,
        match mode {
          "complete" => ModelCallStatus::Completed,
          "interrupt" => ModelCallStatus::Interrupted,
          _ => ModelCallStatus::Failed,
        }
      );
      let entries = read_all(session.reader().get_entries());
      if mode == "fail" {
        assert!(entries.is_empty());
      } else {
        assert!(!entries.is_empty());
        for entry in entries {
          assert_eq!(entry.model_call_id, Some(call.id));
          assert!(entry.recorded_at <= Timestamp::now());
        }
      }
      for record in read_all(session.reader().get_history()) {
        assert!(record.recorded_at <= Timestamp::now());
        if let HistoryItem::Event(id) = record.item {
          let event = session.reader().get_event(id).unwrap().unwrap();
          if matches!(&*event, SessionEvent::ModelStream(_)) {
            assert_eq!(record.model_call_id, Some(call.id));
            assert!(record.recorded_at <= call.finished_at.unwrap());
          }
        }
      }
    }
    let path = temporary_database("call-statistics");
    {
      let storage = Storage::open(&path, StorageOptions::default()).unwrap();
      let mut config = SessionConfig::new("test");
      config.stream = false;
      let mut session = Session::create(storage.clone(), "stats", config).unwrap();
      let input = enqueue(&session, user_message("hello"));
      assert!(session.reader().get_entry(input).unwrap().unwrap().model_call_id.is_none());
      let response = Response {
        messages: vec![
          Message::Assistant { phase: None, content: vec![], metadata: json!(null) },
          Message::Assistant { phase: None, content: vec![], metadata: json!(null) },
        ],
        stop_reason: StopReason::Stop,
        usage: Usage { input_tokens: Some(42), ..Default::default() },
        account_state: None,
      };
      let model = Script::new(vec![Ok(response)]);
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .await
        .unwrap();
      let calls = read_all(session.reader().get_model_calls());
      assert_eq!(calls.len(), 1);
      assert!(calls[0].first_event_at.is_none());
      let entries = read_all(session.reader().get_entries());
      assert_eq!(entries[1].model_call_id, entries[2].model_call_id);
      storage.shutdown().unwrap();
    }
    let storage = Storage::open(&path, StorageOptions::default()).unwrap();
    let session = Session::load(storage.clone(), "stats").unwrap();
    assert_eq!(
      session.reader().get_model_calls().get(0).unwrap().unwrap().usage.input_tokens,
      Some(42)
    );
    let entry = session.reader().get_entry(EntryId(1)).unwrap().unwrap();
    assert_eq!(entry.model_call_id, Some(ModelCallId(0)));
    storage.shutdown().unwrap();
    std::fs::remove_dir_all(path.parent().unwrap()).unwrap();
  });
}

fn session_uses_auto_tools_without_turn_cap() {
  block_on(async {
    let mut request = context().build_request().unwrap();
    request.tool_choice = Some(wish_core::protocol::ToolChoice::Required);
    let mut session = session_from(request);
    assert_eq!(
      session.build_request().unwrap().tool_choice,
      Some(wish_core::protocol::ToolChoice::Auto)
    );
    session.resume().unwrap();
    let mut replies = Vec::new();
    for n in 0..40 {
      replies.push(response(vec![call(&format!("call-{n}"))], StopReason::ToolUse));
    }
    replies.push(response(vec![], StopReason::Stop));
    let model = Script::new(replies);
    let outcome =
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .await
        .unwrap();
    assert!(matches!(outcome, RunOutcome::Completed));
    assert_eq!(model.histories.lock().unwrap().len(), 41);
    assert_eq!(session.reader().get_model_calls().len().unwrap(), 41);
    assert_eq!(
      session.build_request().unwrap().tool_choice,
      Some(wish_core::protocol::ToolChoice::Auto)
    );
    let current = serde_json::to_value(session.get_config()).unwrap();
    assert!(current.get("tool_choice").is_none());
    assert!(current["run"].get("max_turns").is_none());
  });
}

fn generic_retry_uses_caller_policy() {
  use wish_core::utils::retry::{RetryDecision, RetryPolicy, retry};
  block_on(async {
    let policy = RetryPolicy { max_attempts: 3, delay_ms: 0, jitter_ms: 0, linear: false };
    let mut attempts = Vec::new();
    let result = retry(
      &policy,
      |number| {
        attempts.push(number);
        async move { if number < 3 { Err("temporary") } else { Ok(42) } }
      },
      |_| RetryDecision::Retry { minimum_delay_ms: None },
    )
    .await;
    assert_eq!(result, Ok(42));
    assert_eq!(attempts, [1, 2, 3]);
    attempts.clear();
    let result: Result<(), &str> = retry(
      &policy,
      |number| {
        attempts.push(number);
        async { Err("permanent") }
      },
      |_| RetryDecision::Stop,
    )
    .await;
    assert_eq!(result, Err("permanent"));
    assert_eq!(attempts, [1]);
    attempts.clear();
    let result: Result<(), &str> = retry(
      &policy,
      |number| {
        attempts.push(number);
        async { Err("temporary") }
      },
      |_| RetryDecision::Retry { minimum_delay_ms: None },
    )
    .await;
    assert_eq!(result, Err("temporary"));
    assert_eq!(attempts, [1, 2, 3]);
    assert_eq!(policy.calculate_backoff_ms(1, Some(200)), 200);
  });
}

/// A failed/successful upstream without sockets or real backoff waits.
struct RetryWire {
  calls: Arc<AtomicUsize>,
  fail_until: usize,
  error: Error,
}
impl wish_core::protocol::attempt::Transport for RetryWire {
  type Stream = Body;
  async fn execute(
    &self,
    _: &wish_core::protocol::attempt::Call,
  ) -> Result<wish_core::protocol::attempt::Reply, Error> {
    let number = self.calls.fetch_add(1, Ordering::SeqCst);
    if number < self.fail_until {
      return Err(self.error.clone());
    }
    Ok(wish_core::protocol::attempt::Reply {
      status: 200, headers: vec![],
      body: serde_json::to_vec(&json!({"choices":[{"index":0,"message":{"role":"assistant","content":"hello"},"finish_reason":"stop"}]})).unwrap(),
    })
  }
  async fn execute_stream(&self, _: &wish_core::protocol::attempt::Call) -> Result<Body, Error> {
    let number = self.calls.fetch_add(1, Ordering::SeqCst);
    if number < self.fail_until {
      return Err(self.error.clone());
    }
    let chunk = json!({"choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":"stop"}]});
    Ok(Body(Some(format!("data: {chunk}\n\ndata: [DONE]\n\n").into_bytes())))
  }
}

fn upstream_retry_policies_and_progress() {
  use wish_core::client::{Client, RetryPhase, RetryStatus};
  use wish_core::protocol::{
    endpoint::{AuthScheme, Credentials, Endpoint},
    model_use::ModelUseProtocol,
  };
  use wish_core::utils::retry::RetryPolicy;
  let model = RetryPolicy::model();
  let auxiliary = RetryPolicy::auxiliary();
  assert_eq!(model.max_attempts, 6, "five retries plus original");
  assert_eq!(auxiliary.max_attempts, 4, "three retries plus original");
  for _ in 0..100 {
    for retry in 1..=5 {
      let wait = model.calculate_backoff_ms(retry, None);
      assert!((5_000 * u64::from(retry)..6_000 * u64::from(retry)).contains(&wait));
      assert!((90_000..90_000 + 1_000 * u64::from(retry)).contains(&model.calculate_backoff_ms(retry, Some(90_000))));
    }
    for retry in 1..=3 {
      assert!((2_000..3_000).contains(&auxiliary.calculate_backoff_ms(retry, None)));
    }
  }
  let upstream = Error::Upstream {
    status: Some(503),
    code: None,
    message: "unavailable".into(),
    retry_after_ms: None,
  };
  let make = |fail_until: usize, error: Error, fast: bool| {
    let calls = Arc::new(AtomicUsize::new(0));
    let progress: Arc<Mutex<Vec<RetryStatus>>> = Arc::new(Mutex::new(vec![]));
    let log = progress.clone();
    let mut client = Client::new(
      ModelUseProtocol::OpenAiChat(Default::default()),
      Endpoint::new("https://example.invalid", "/v1/chat/completions", AuthScheme::Bearer(None))
        .unwrap(),
      RetryWire { calls: calls.clone(), fail_until, error },
    )
    .with_credentials(Credentials::from_api_key("test"))
    .with_model_list(wish_core::protocol::model_list::ModelListProtocol::OpenAiModels)
    .with_retry_observer(Arc::new(move |status| log.lock().unwrap().push(status.clone())));
    if fast {
      let immediate = |p: RetryPolicy| RetryPolicy { delay_ms: 0, jitter_ms: 0, ..p };
      client = client.with_retry_policies(immediate(model), immediate(auxiliary));
    }
    (client, calls, progress)
  };
  block_on(async {
    for stream in [false, true] {
      let mut request = context().build_request().unwrap();
      request.stream = stream;
      let (client, calls, log) = make(usize::MAX, upstream.clone(), true);
      assert!(client.call(&request).await.is_err());
      assert_eq!(calls.load(Ordering::SeqCst), 6);
      let events = log.lock().unwrap();
      assert_eq!(events.iter().filter(|s| s.phase == RetryPhase::Waiting).count(), 5);
      assert!(events.iter().all(|s| s.max_retries == 5 && s.request_id == events[0].request_id));
      assert_eq!(events.last().unwrap().phase, RetryPhase::Finished);
      drop(events);
      let (client, calls, log) = make(2, upstream.clone(), true);
      assert!(client.call(&request).await.is_ok());
      assert_eq!(calls.load(Ordering::SeqCst), 3);
      assert_eq!(log.lock().unwrap().last().unwrap().phase, RetryPhase::Finished);
    }
    let query = wish_core::protocol::model_list::ModelListQuery::first(
      "https://example.invalid",
      "/v1/models",
    );
    let read_error = Error::Transport(wish_core::protocol::error::TransportFailure {
      retryable: false,
      message: "read body: connection reset".into(),
    });
    let (client, calls, log) = make(usize::MAX, read_error.clone(), true);
    assert!(client.get_model_list(&query).await.is_err());
    assert_eq!(calls.load(Ordering::SeqCst), 4, "read-only body failures can retry");
    assert_eq!(log.lock().unwrap()[0].max_retries, 3);
    let request = context().build_request().unwrap();
    let (client, calls, log) = make(usize::MAX, read_error, true);
    assert!(client.call(&request).await.is_err());
    assert_eq!(calls.load(Ordering::SeqCst), 1, "model body failures cannot replay");
    assert!(log.lock().unwrap().is_empty());
    let calls = Arc::new(AtomicUsize::new(0));
    let log: Arc<Mutex<Vec<RetryStatus>>> = Arc::new(Mutex::new(vec![]));
    let progress = log.clone();
    let client = wish_core::extensions::shared::read::ReadClient::new(
      RetryWire { calls: calls.clone(), fail_until: usize::MAX, error: upstream.clone() },
      Credentials::from_api_key("test"),
      RetryPolicy { delay_ms: 0, jitter_ms: 0, ..auxiliary },
      Some(Arc::new(move |status| progress.lock().unwrap().push(status.clone()))),
    );
    let search =
      wish_core::extension_host::search::SearchQuery { query: "test".into(), ..Default::default() };
    assert!(
      client
        .search("deepseek_search".parse().unwrap(), &search, None, &[])
        .await
        .is_err()
    );
    assert_eq!(calls.load(Ordering::SeqCst), 4, "search gets only the auxiliary budget");
    assert_eq!(log.lock().unwrap()[0].max_retries, 3);
    let denied = Error::Upstream {
      status: Some(401),
      code: None,
      message: "denied".into(),
      retry_after_ms: None,
    };
    let (client, calls, log) = make(usize::MAX, denied, true);
    assert!(client.get_model_list(&query).await.is_err());
    assert_eq!(calls.load(Ordering::SeqCst), 1);
    assert!(log.lock().unwrap().is_empty());
    let (client, calls, log) = make(usize::MAX, upstream, false);
    assert!(
      tokio::time::timeout(std::time::Duration::from_millis(20), client.call(&request))
        .await
        .is_err()
    );
    assert_eq!(calls.load(Ordering::SeqCst), 1, "cancellation stops the sleeping retry");
    let log = log.lock().unwrap();
    assert_eq!(log.len(), 2);
    assert_eq!(log[0].phase, RetryPhase::Waiting);
    assert!(log[0].retry_at >= log[0].observed_at + 5_000);
    assert_eq!(log[1].phase, RetryPhase::Finished, "cancelled retry must clear UI state");
  });
}

fn upstream_retry_live_snapshot() {
  use wish_core::client::{RetryOperation, RetryPhase, RetryStatus};
  let mut live = wish_core::server_preview::LivePreview::default();
  let mut status = RetryStatus {
    request_id: "model".into(),
    operation: RetryOperation::Model,
    phase: RetryPhase::Waiting,
    retry: 1,
    max_retries: 5,
    delay_ms: 5_500,
    observed_at: 1_000,
    retry_at: 6_500,
    error: Error::Transport(wish_core::protocol::error::TransportFailure {
      retryable: true,
      message: "connect failed".into(),
    }),
  };
  live.observe_retry(&status);
  let snapshot = live.snapshot(json!({"status":{"running":true}}));
  assert_eq!(snapshot["retries"][0]["retry"], 1);
  assert_eq!(snapshot["retries"][0]["retry_at"], 6_500);
  assert_eq!(snapshot["retries"][0]["error"]["Transport"]["message"], "connect failed");
  assert!(snapshot["server_time"].as_u64().unwrap() > 0);
  let mut search = status.clone();
  search.request_id = "search".into();
  search.operation = RetryOperation::WebSearch;
  search.max_retries = 3;
  live.observe_retry(&search);
  status.phase = RetryPhase::Attempting;
  live.observe_retry(&status);
  assert_eq!(live.snapshot(json!({}))["retries"].as_array().unwrap().len(), 2);
  status.phase = RetryPhase::Finished;
  live.observe_retry(&status);
  let snapshot = live.snapshot(json!({}));
  assert_eq!(snapshot["retries"].as_array().unwrap().len(), 1);
  assert_eq!(snapshot["retries"][0]["request_id"], "search");
  search.phase = RetryPhase::Finished;
  live.observe_retry(&search);
  let snapshot = live.snapshot(json!({}));
  assert_eq!(snapshot["retries"], json!([]));
  assert_eq!(snapshot["revision"], 5);
  use wish_core::protocol::StreamEvent;
  use wish_core::session::SessionEvent;
  live.observe(&SessionEvent::ModelStream(StreamEvent::TextDelta { index:0,delta:"kept".into() }));
  live.observe(&SessionEvent::ModelStream(StreamEvent::Checkpoint { revision:1 }));
  live.observe(&SessionEvent::ModelStream(StreamEvent::TextDelta { index:0,delta:" discarded".into() }));
  let snapshot=live.snapshot(json!({}));
  assert_eq!(snapshot["stream_checkpoint"]["events"][0]["ModelStream"]["TextDelta"]["delta"],"kept");
  live.observe(&SessionEvent::ModelStream(StreamEvent::Rewind { revision:1 }));
  live.observe(&SessionEvent::ModelStream(StreamEvent::Recovering { attempt:1,delay_ms:0 }));
  live.observe(&SessionEvent::ModelStream(StreamEvent::TextDelta { index:0,delta:" done".into() }));
  let snapshot=live.snapshot(json!({}));
  assert_eq!(snapshot["live_events"][0]["ModelStream"]["TextDelta"]["delta"],"kept done");
  assert!(!snapshot["live_events"].to_string().contains("Recovering"));
}

fn session_interrupt_is_scoped_to_current_run() {
  block_on(async {
    let mut session = context();
    let model = EventModel(Mutex::new(Some(Events {
      events: VecDeque::from([
        Ok(StreamEvent::BlockStart { index: 0, kind: BlockKind::Text }),
        Ok(StreamEvent::TextDelta { index: 0, delta: "kept".into() }),
      ]),
      pending: true,
      protocol: None,
    })));
    // A run is interrupted through the control it was given; a caller makes one per run.
    let control = ExecutionControl::new();
    let runner = wish_core::executor::run(&model, &mut session, &Executor, &control, |_| {});
    let interrupt = async {
      tokio::time::sleep(std::time::Duration::from_millis(20)).await;
      control.cancel();
    };
    let (result, ()) = futures_util::future::join(runner, interrupt).await;
    assert!(matches!(result.unwrap(), RunOutcome::Interrupted));
    assert!(!session.build_request().unwrap().conversation.is_empty());
    session.resume().unwrap();
    let model = Script::new(vec![response(vec![], StopReason::Stop)]);
    let fresh = ExecutionControl::new();
    let result =
      wish_core::executor::run(&model, &mut session, &Executor, &fresh, |_| {}).await.unwrap();
    assert!(matches!(result, RunOutcome::Completed));

    // An observer can interrupt synchronously before any tool starts.
    session.resume().unwrap();
    let model = Script::new(vec![response(vec![call("a")], StopReason::ToolUse)]);
    let control = ExecutionControl::new();
    let result = wish_core::executor::run(&model, &mut session, &Executor, &control, |event| {
      if matches!(event, SessionEvent::ToolStarted(_)) {
        control.cancel();
      }
    })
    .await
    .unwrap();
    assert!(matches!(result, RunOutcome::Interrupted));
    assert!(
      matches!(session.build_request().unwrap().conversation.last(),Some(Message::ToolResult{content,..}) if content["status"]=="cancelled")
    );
    assert!(!fresh.is_cancelled());

    // A dropped future cancels the work scoped to its run, not the caller's control, and leaves the
    // persisted phase active.
    session.resume().unwrap();
    use futures_util::FutureExt;
    let model = PendingModel;
    assert!(
      wish_core::executor::run(&model, &mut session, &Executor, &fresh, |_| {})
        .now_or_never()
        .is_none()
    );
    assert!(!fresh.is_cancelled());
    assert!(matches!(session.get_state(), SessionState::CallingModel { .. }));
  });
}

struct ContinueModel {
  replies: Mutex<VecDeque<CallResponse<Events>>>,
  requests: Mutex<Vec<Request>>,
}
impl ModelCaller for ContinueModel {
  type Stream = Events;
  async fn call(&self, request: &Request) -> Result<CallResponse<Events>, Error> {
    self.requests.lock().unwrap().push(request.clone());
    Ok(self.replies.lock().unwrap().pop_front().expect("unexpected continuation"))
  }
}
fn text_response(text: &str, stop: StopReason, input: u64, output: u64) -> CallResponse<Events> {
  CallResponse::Complete(Box::new(Response {
    messages: vec![Message::Assistant {
      phase: None,
      content: vec![wish_core::protocol::ContentBlock::Text { text: text.into() }],
      metadata: json!(null),
    }],
    stop_reason: stop,
    usage: Usage { input_tokens: Some(input), output_tokens: Some(output), ..Default::default() },
    account_state: None,
  }))
}
fn text_stream(text: &str, stop: Option<StopReason>, usage: Usage) -> CallResponse<Events> {
  let mut events = VecDeque::from([
    Ok(StreamEvent::BlockStart { index: 0, kind: BlockKind::Text }),
    Ok(StreamEvent::TextDelta { index: 0, delta: text.into() }),
    Ok(StreamEvent::Usage(usage)),
  ]);
  if let Some(stop) = stop {
    // Leave an incomplete tool block at the cap: strict finish would reject it.
    if stop == StopReason::MaxOutputLengthExceeded {
      events.push_back(Ok(StreamEvent::BlockStart { index: 1, kind: BlockKind::ToolUse }));
      events.push_back(Ok(StreamEvent::ToolUseDelta {
        index: 1,
        call_id: Some("cut".into()),
        name: Some("test".into()),
        arguments: "{\"x\":".into(),
      }));
      events.push_back(Ok(StreamEvent::BlockEnd { index: 1 }));
    }
    events.push_back(Ok(StreamEvent::BlockEnd { index: 0 }));
    events.push_back(Ok(StreamEvent::Stop(stop)));
  }
  CallResponse::Stream(Events { events, pending: stop.is_none(), protocol: None })
}
fn reasoning_only_chat_continuation() {
  use wish_core::protocol::model_use::request::openai_chat::{render, ChatCompletionApiCompatMode as Mode};
  block_on(async {
    let mut session = context();
    let mut replies = VecDeque::new();
    for thought in ["segment-A", "segment-B"] {
      replies.push_back(CallResponse::Stream(Events {
        protocol: Some(ModelUseProtocol::OpenAiChat(Mode::Zai)), pending: false,
        events: VecDeque::from([
          Ok(StreamEvent::BlockStart { index: 0, kind: BlockKind::Reasoning }),
          Ok(StreamEvent::ReasoningDelta { index: 0, delta: thought.into() }),
          Ok(StreamEvent::BlockEnd { index: 0 }),
          Ok(StreamEvent::Stop(StopReason::MaxOutputLengthExceeded)),
        ]),
      }));
    }
    replies.push_back(text_stream("answer", Some(StopReason::Stop), Usage::default()));
    let model = ContinueModel { replies: Mutex::new(replies), requests: Mutex::new(vec![]) };
    let outcome = wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {}).await.unwrap();
    assert!(matches!(outcome, RunOutcome::Completed));
    let requests = model.requests.lock().unwrap();
    assert_eq!(requests.len(), 3);
    for mode in [Mode::Zai, Mode::Mistral, Mode::Official, Mode::Compatible] {
      let body = render(&requests[2], mode).unwrap();
      let messages = body["messages"].as_array().unwrap();
      let expected = match mode {
        Mode::Zai => vec![
          json!({"role":"assistant","content":"","reasoning_content":"segment-A"}),
          json!({"role":"assistant","content":"","reasoning_content":"segment-B"}),
        ],
        Mode::Mistral => ["segment-A", "segment-B"].iter().map(|text| json!({
          "role":"assistant","content":[{"type":"thinking","closed":true,"thinking":[{"type":"text","text":text}]}]
        })).collect(),
        _ => Vec::new(),
      };
      let assistant: Vec<_> = messages.iter().filter(|m| m["role"] == "assistant").cloned().collect();
      assert_eq!(assistant, expected);
      for (index, current) in messages.iter().enumerate().filter(|(_, m)| m["role"] == "assistant") {
        assert_eq!(messages[index + 1]["role"], "user", "{current}");
      }
    }
    let wire = ModelUseProtocol::MistralConversations.render(&requests[2]).unwrap();
    let inputs = wire["inputs"].as_array().unwrap();
    let mut thoughts = Vec::new();
    for pair in inputs.windows(2).filter(|pair| pair[0]["role"] == "assistant") {
      assert_eq!(pair[1]["role"], "user");
      assert_eq!(pair[0]["content"][0]["type"], "thinking");
      thoughts.push(pair[0]["content"][0]["thinking"][0]["text"].as_str().unwrap());
    }
    assert_eq!(thoughts, ["segment-A", "segment-B"]);
  });
}

fn executor_continues_output_limits() {
  block_on(async {
    for streaming in [false, true] {
      let mut session = context();
      let mut config = session.get_config().clone();
      config.stream = streaming;
      session.set_config(config).unwrap();
      let usage = Usage { input_tokens: Some(10), output_tokens: Some(2), ..Default::default() };
      let replies = if streaming {
        vec![
          text_stream("first", Some(StopReason::MaxOutputLengthExceeded), usage),
          text_stream("second", Some(StopReason::Stop), usage),
        ]
      } else {
        vec![
          text_response("first", StopReason::MaxOutputLengthExceeded, 10, 2),
          text_response("second", StopReason::Stop, 10, 2),
        ]
      };
      let model =
        ContinueModel { replies: Mutex::new(replies.into()), requests: Mutex::new(vec![]) };
      let mut stops = Vec::new();
      let mut starts = Vec::new();
      let result = wish_core::executor::run(
        &model,
        &mut session,
        &Executor,
        &ExecutionControl::new(),
        |event| match event {
          SessionEvent::ModelStream(StreamEvent::Stop(stop)) => stops.push(*stop),
          SessionEvent::ModelStream(StreamEvent::BlockStart { index, .. }) => starts.push(*index),
          _ => {}
        },
      )
      .await
      .unwrap();
      assert!(matches!(result, RunOutcome::Completed));
      let requests = model.requests.lock().unwrap();
      assert_eq!(requests.len(), 2);
      assert!(requests[1].conversation.iter().any(|m| matches!(m, Message::Assistant { .. })));
      assert!(matches!(requests[1].conversation.last(), Some(Message::User { .. })));
      assert!(
        !requests[1]
          .conversation
          .iter()
          .any(|m| matches!(m, Message::ToolUse { .. } | Message::ToolResult { .. }))
      );
      let entries = read_all(session.reader().get_entries());
      assert_eq!(entries.len(), 2);
      assert!(entries.iter().all(|entry| matches!(entry.message, Message::Assistant { .. })));
      assert_eq!(entries[0].model_call_id, entries[1].model_call_id);
      let calls = read_all(session.reader().get_model_calls());
      assert_eq!(calls.len(), 1);
      assert_eq!(calls[0].usage.input_tokens, Some(20));
      assert_eq!(calls[0].usage.output_tokens, Some(4));
      assert_eq!(calls[0].stop_reason, Some(StopReason::Stop));
      if streaming {
        assert_eq!(stops, [StopReason::Stop]);
        assert_eq!(starts, [0, 1, 2]);
      }
    }
    // Interrupt the second request; replay includes the already completed first fragment.
    let mut session = context();
    let control = ExecutionControl::new();
    let model = ContinueModel {
      replies: Mutex::new(
        vec![
          text_response("first", StopReason::MaxOutputLengthExceeded, 10, 2),
          text_stream("second", None, Usage::default()),
        ]
        .into(),
      ),
      requests: Mutex::new(vec![]),
    };
    let result = wish_core::executor::run(&model, &mut session, &Executor, &control, |event| {
      if matches!(event, SessionEvent::ModelStream(StreamEvent::TextDelta { .. })) {
        control.cancel();
      }
    })
    .await
    .unwrap();
    assert!(matches!(result, RunOutcome::Interrupted));
    assert_eq!(session.reader().get_entries().len().unwrap(), 2);
    // Repeated and empty output-limit replies continue until the model reports completion.
    let mut session = context();
    let model = ContinueModel {
      replies: Mutex::new(
        vec![
          text_response("same", StopReason::MaxOutputLengthExceeded, 1, 1),
          text_response("same", StopReason::MaxOutputLengthExceeded, 1, 1),
          text_response("", StopReason::MaxOutputLengthExceeded, 1, 0),
          text_response("done", StopReason::Stop, 1, 1),
        ]
        .into(),
      ),
      requests: Mutex::new(vec![]),
    };
    let result =
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .await
        .unwrap();
    assert!(matches!(result, RunOutcome::Completed));
    assert_eq!(model.requests.lock().unwrap().len(), 4);
    let conversation = session.build_request().unwrap().conversation;
    let text: String = conversation
      .iter()
      .filter_map(|message| match message {
        Message::Assistant { content, .. } => Some(
          content
            .iter()
            .filter_map(|block| match block {
              wish_core::protocol::ContentBlock::Text { text } => Some(text.as_str()),
              _ => None,
            })
            .collect::<String>(),
        ),
        _ => None,
      })
      .collect();
    assert_eq!(text, "samesamedone");
    // Buffered malformed tool arguments at an explicit length cap must not hide usable text.
    let response=wish_core::protocol::model_use::response::openai_chat::decode(&json!({"choices":[{"finish_reason":"length","message":{"content":"kept","tool_calls":[{"id":"a","function":{"name":"test","arguments":"{"}}]}}]}),Default::default()).unwrap();
    assert_eq!(response.messages.len(), 1);
  });
}

struct CompactModel {
  protocol: wish_core::protocol::model_use::ModelUseProtocol,
  requests: Mutex<Vec<Request>>,
  counts: Mutex<Vec<Request>>,
  main_calls: Mutex<usize>,
  reject_first: bool,
  count_api: bool,
  count_error: bool,
  input_usage: u64,
  summary_tools_if_allowed: bool,
  ignore_summary_tool_choice: bool,
}
impl CompactModel {
  fn new(reject_first: bool, count_api: bool) -> Self {
    Self {
      requests: Mutex::new(vec![]),
      counts: Mutex::new(vec![]),
      main_calls: Mutex::new(0),
      reject_first,
      count_api,
      count_error: false,
      input_usage: 20,
      protocol: wish_core::protocol::model_use::ModelUseProtocol::GoogleGenerateContent,
      summary_tools_if_allowed: false,
      ignore_summary_tool_choice: false,
    }
  }
}
impl ModelCaller for CompactModel {
  type Stream = Events;
  fn get_model_use_protocol(&self) -> Option<wish_core::protocol::model_use::ModelUseProtocol> {
    Some(self.protocol)
  }
  async fn count_tokens(
    &self,
    request: &Request,
  ) -> Result<Option<wish_core::protocol::TokenCount>, Error> {
    self.counts.lock().unwrap().push(request.clone());
    if self.count_error {
      return Err(Error::Transport(wish_core::protocol::error::TransportFailure {
        retryable: false,
        message: "counter failed".into(),
      }));
    }
    Ok(self.count_api.then_some(wish_core::protocol::TokenCount {
      input_tokens: request.conversation.len() as u64 * 10,
      cached_input_tokens: None,
    }))
  }
  async fn call(&self, request: &Request) -> Result<CallResponse<Events>, Error> {
    self.requests.lock().unwrap().push(request.clone());
    let summary = is_summary_request(request);
    if summary {
      if self.ignore_summary_tool_choice
        || (self.summary_tools_if_allowed && !request.tools.is_empty() && request.tool_choice != Some(wish_core::protocol::ToolChoice::None))
      {
        return Ok(CallResponse::Complete(Box::new(response(vec![call("summary-must-not-execute")], StopReason::ToolUse)?)));
      }
      return Ok(text_response("summary", StopReason::Stop, 10, 1));
    }
    let mut calls = self.main_calls.lock().unwrap();
    *calls += 1;
    if self.reject_first && *calls == 1 {
      return Err(Error::Upstream {
        status: Some(400),
        code: Some("context_length_exceeded".into()),
        message: "context too long".into(),
        retry_after_ms: None,
      });
    }
    Ok(text_response("answer", StopReason::Stop, self.input_usage, 1))
  }
}
fn compact_session() -> Session {
  let mut session = session_from(Request {
    stream: false,
    model: "test".into(),
    conversation: vec![
      Message::System {
        metadata: json!({"fixed":true}),
        content: vec![wish_core::protocol::ContentBlock::Text { text: "fixed".into() }],
      },
      user_message("old"),
      assistant("old answer"),
      user_message("recent"),
      assistant("recent answer"),
    ],
    tools: vec![Tool { name: "test".into(), description: String::new(), input_schema: json!({}) }],
    tool_choice: None,
    max_output_tokens: None,
    reasoning: None,
    cache: None,
  });
  let mut config = session.get_config().clone();
  config.compaction = Some(CompactionConfig {
    trigger_tokens: 100,
    target_tokens: 30,
    segment_tokens: 10,
    estimator: Default::default(),
  });
  session.set_config(config).unwrap();
  session
}
fn assistant(text: &str) -> Message {
  Message::Assistant {
    phase: None,
    metadata: Default::default(),
    content: vec![wish_core::protocol::ContentBlock::Text { text: text.into() }],
  }
}
fn compaction_counts_trims_and_preserves_structure() {
  block_on(async {
    let model = CompactModel::new(false, true);
    let mut session = compact_session();
    let original = active_entries(&session);
    wish_core::executor::compaction::compact(
      &model,
      &mut session,
      &ExecutionControl::new(),
      |_| {},
    )
    .await
    .unwrap();
    assert!(!matches!(session.get_state(), SessionState::Suspended { .. }));
    let ids = active_entries(&session);
    assert_eq!(ids, vec![original[0], EntryId(5), original[3], original[4]]);
    let notice = session.reader().get_entries().get(5).unwrap().unwrap();
    assert!(matches!(&notice.message,Message::Developer {metadata,..} if metadata["source"] == "wish_compaction_notice"));
    assert_eq!(session.reader().get_entries().len().unwrap(), 6);
    assert_eq!(session.get_active_generation().unwrap().compaction_cursor, 2);
    let first = session.reader().get_generation_entry_ids(GenerationId(0)).unwrap();
    assert_eq!(read_all(first), original);
    assert!(read_all(session.reader().get_events()).iter().any(|event| matches!(event,
      SessionEvent::ContextCompacted { measurement, .. }
        if matches!(measurement.source, TokenMeasurementSource::ProviderCount))));
    // Tool pairs and Gemini signature attachments survive or disappear as a whole.
    let mut request = compact_session().build_request().unwrap();
    let mut signed = vec![
      user_message("task"),
      Message::Reasoning {
        source_model: None,
        metadata: Default::default(),
        plaintext: String::new(),
        display: None,
        signature: "signature".into(),
        ciphertext: String::new(),
        replay_item: None,
        opaque_kind: Some(wish_core::protocol::ReasoningOpaqueKind::GoogleSignature),
      },
      call("id"),
      Message::ToolResult {
        metadata: Default::default(),
        call_id: "id".into(),
        name: "test".into(),
        content: json!({"done":true}),
      },
      assistant("tool answer"),
      user_message("latest"),
      assistant("latest answer"),
    ];
    request.conversation.truncate(1);
    request.conversation.append(&mut signed);
    let mut session = session_from(request);
    let config = compact_session().get_config().clone();
    session.set_config(config).unwrap();
    wish_core::executor::compaction::compact(
      &model,
      &mut session,
      &ExecutionControl::new(),
      |_| {},
    )
    .await
    .unwrap();
    let request = session.build_request().unwrap();
    model.validate_request(&request).await.unwrap();
    assert_eq!(request.conversation.len(), 4);
    assert!(matches!(&request.conversation[1],Message::Developer{metadata,..} if metadata["source"] == "wish_compaction_notice"));
    assert!(!request.conversation.iter().any(|message| matches!(
      message,
      Message::ToolUse { .. } | Message::ToolResult { .. } | Message::Reasoning { .. }
    )));
    // No count endpoint uses an explicitly labelled local estimate.
    let model = CompactModel::new(false, false);
    let mut session = compact_session();
    let mut config = session.get_config().clone();
    let mut trimmed = session.build_request().unwrap();
    trimmed.conversation.drain(1..3);
    let target = config.compaction.as_ref().unwrap().estimator.estimate_request(&trimmed);
    config.compaction.as_mut().unwrap().target_tokens = target;
    config.compaction.as_mut().unwrap().trigger_tokens = target + 100;
    session.set_config(config).unwrap();
    wish_core::executor::compaction::compact(
      &model,
      &mut session,
      &ExecutionControl::new(),
      |_| {},
    )
    .await
    .unwrap();
    assert!(read_all(session.reader().get_events()).iter().any(|event| matches!(event,
      SessionEvent::ContextCompacted { measurement, .. }
        if matches!(measurement.source, TokenMeasurementSource::Estimate))));
    // An upstream rejection forces replacement and retries, without an initial usage sample.
    let model = CompactModel::new(true, true);
    let mut session = compact_session();
    session.resume().unwrap();
    let result =
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .await
        .unwrap();
    assert!(matches!(result, RunOutcome::Completed), "{result:?}");
    assert_eq!(*model.main_calls.lock().unwrap(), 2);
    assert!(read_all(session.reader().get_events()).iter().any(|event| matches!(
      event,
      SessionEvent::ContextCompacted { reason: CompactionReason::ContextRejected, .. }
    )));
  });
}
fn compaction_summary_disables_tools() {
  block_on(async {
    for ignores_constraint in [false, true] {
      let mut model = CompactModel::new(false, true);
      model.input_usage = 1000;
      model.summary_tools_if_allowed = true;
      model.ignore_summary_tool_choice = ignores_constraint;
      let mut session = compact_session();
      let mut config = session.get_config().clone();
      config.compaction.as_mut().unwrap().target_tokens = 60;
      session.set_config(config).unwrap();
      session.resume().unwrap();
      assert!(matches!(wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {}).await.unwrap(), RunOutcome::Completed));
      session.resume().unwrap(); // Only a new foreground turn needs the usage-triggered cutover.
      let outcome = wish_core::executor::run(
        &model, &mut session, &Executor, &ExecutionControl::new(), |_| {}
      ).await.unwrap();
      if ignores_constraint {
        assert!(matches!(outcome, RunOutcome::Failed(Error::Malformed(ref message))
          if message.contains("summary response requested a tool") && message.contains("no tool was executed")), "{outcome:?}");
      } else {
        assert!(matches!(outcome, RunOutcome::Completed), "{outcome:?}");
      }
      let requests = model.requests.lock().unwrap();
      let summaries: Vec<_> = requests.iter().filter(|r| is_summary_request(r)).collect();
      assert!(!summaries.is_empty());
      for request in summaries {
        assert_eq!(request.tool_choice, Some(wish_core::protocol::ToolChoice::None));
        assert!(!request.tools.is_empty());
        let wire = wish_core::protocol::model_use::request::google_generate_content::render(request).unwrap();
        assert_eq!(wire["toolConfig"]["functionCallingConfig"]["mode"], "NONE");
      }
      for request in requests.iter().filter(|r| !is_summary_request(r)) {
        assert_eq!(request.tool_choice, Some(wish_core::protocol::ToolChoice::Auto));
      }
      assert!(!read_all(session.reader().get_entries()).iter().any(|entry|
        matches!(&entry.message, Message::ToolUse { call_id, .. } | Message::ToolResult { call_id, .. }
          if call_id == "summary-must-not-execute")));
    }
  });
}

fn compaction_grafts_and_keeps_progress() {
  block_on(async {
    let mut model = CompactModel::new(false, true);
    let mut session = compact_session();
    let mut config = session.get_config().clone();
    config.compaction.as_mut().unwrap().segment_tokens = 1;
    session.set_config(config).unwrap();
    session.resume().unwrap();
    let result =
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .await
        .unwrap();
    assert!(matches!(result, RunOutcome::Completed), "{result:?}");
    assert!(!read_all(session.reader().get_events()).iter().any(|event| matches!(event,
      SessionEvent::CompactionSummaryStarted { .. }
    )), "an idle boundary does not start speculative work");
    session.resume().unwrap();
    let result =
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .await
        .unwrap();
    assert!(matches!(result, RunOutcome::Completed), "{result:?}");
    assert!(!read_all(session.reader().get_events()).iter().any(|event| matches!(event,
      SessionEvent::CompactionSummaryStarted { .. }
    )), "even a new turn does not start a summary before cutover");
    let original = active_entries(&session);
    let mut config = session.get_config().clone();
    config.compaction.as_mut().unwrap().target_tokens = 70;
    session.set_config(config).unwrap();
    model.input_usage = 100;
    session.resume().unwrap();
    let result =
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .await
        .unwrap();
    assert!(matches!(result, RunOutcome::Completed), "{result:?}");
    assert_eq!(&active_entries(&session)[..original.len()], &original[..]);
    let original = active_entries(&session);
    session.resume().unwrap();
    assert!(matches!(wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {}).await.unwrap(), RunOutcome::Completed));
    let summaries: Vec<_> = read_all(session.reader().get_events())
      .into_iter()
      .filter_map(|event| match event {
        SessionEvent::CompactionSummary { entry, source_end, .. } => Some((entry, source_end)),
        _ => None,
      })
      .collect();
    assert_eq!(summaries.len(), 1);
    assert_eq!(summaries[0].1, 3);
    let entries = active_entries(&session);
    // Activation annotates a copy; the previously published summary remains immutable.
    assert_ne!(entries[1], summaries[0].0);
    let summary_text = |id: EntryId| {
      let entry = session.reader().get_entries().get(id.0 as u64).unwrap().unwrap();
      let Message::User {content,..} = &entry.message else {panic!("expected user summary")};
      let wish_core::protocol::ContentBlock::Text{text} = &content[0] else {panic!("expected summary text")};
      text.clone()
    };
    assert!(summary_text(entries[1]).starts_with(&format!("{}\n\n[Context compacted at history #",summary_text(summaries[0].0))));
    assert_eq!(entries[0], original[0]);
    assert_eq!(&entries[2..entries.len()-1], &original[3..]);
    assert_eq!(session.get_active_generation().unwrap().compaction_cursor, 2);
    let seeded = read_all(
      session
        .reader()
        .get_generation_entry_ids(session.get_standby_generation().unwrap().id)
        .unwrap(),
    );
    assert_eq!(seeded, entries[..2]);
    let requests = model.requests.lock().unwrap();
    assert_eq!(requests.len(), 5); // Four main responses + one summary; no forced tail summary/handoff.
    assert!(read_all(session.reader().get_events()).iter().any(|event| matches!(
      event,
      SessionEvent::ContextCompacted { reason: CompactionReason::Usage, .. }
    )));
  });
}

fn compaction_cancellation_and_count_failure() {
  block_on(async {
    let mut model = CompactModel::new(false, true);
    model.count_error = true;
    let mut session = compact_session();
    let original = active_entries(&session);
    let result = wish_core::executor::compaction::compact(
      &model,
      &mut session,
      &ExecutionControl::new(),
      |_| {},
    )
    .await
    .unwrap();
    assert!(matches!(result, RunOutcome::Failed(Error::Transport(_))), "{result:?}");
    assert_eq!(active_entries(&session), original); // Configured count failure never falls back.
    let model = CompactModel::new(false, true);
    let mut session = compact_session();
    let original = active_entries(&session);
    let control = ExecutionControl::new();
    let result =
      wish_core::executor::compaction::compact(&model, &mut session, &control, |event| {
        if matches!(event, SessionEvent::StateChanged { to: SessionPhase::Compacting, .. }) {
          control.cancel();
        }
      })
      .await
      .unwrap();
    assert!(matches!(result, RunOutcome::Interrupted), "{result:?}");
    assert_eq!(active_entries(&session), original);
    assert!(model.counts.lock().unwrap().is_empty());
    assert!(matches!(session.get_state(), SessionState::Suspended { .. }));
    // A target smaller than the protected prompt plus valid suffix fails without a cutover.
    let mut session = compact_session();
    let mut config = session.get_config().clone();
    config.compaction.as_mut().unwrap().target_tokens = 1;
    session.set_config(config).unwrap();
    let result = wish_core::executor::compaction::compact(
      &model,
      &mut session,
      &ExecutionControl::new(),
      |_| {},
    )
    .await
    .unwrap();
    assert!(matches!(result, RunOutcome::Failed(Error::Build(_))), "{result:?}");
    assert_eq!(session.get_active_generation().unwrap().id, GenerationId(0));
    let estimator = TokenEstimator::default();
    let mut image = Message::User {
      metadata: json!(null),
      content: vec![wish_core::protocol::ContentBlock::Image {
        mime_type: "image/png".into(),
        data_base64: "small".into(),
      }],
    };
    let size = estimator.estimate_message(&image);
    image.set_metadata(json!({"huge":"x".repeat(100000)}));
    if let Message::User { content, .. } = &mut image {
      content[0] = wish_core::protocol::ContentBlock::Image {
        mime_type: "image/png".into(),
        data_base64: "x".repeat(100000),
      };
    }
    assert_eq!(estimator.estimate_message(&image), size);
  });
}

fn check_session_storage_kinds() {
  use wish_core::storage::{Storage, StorageOptions};
  let mode = std::env::args().nth(2).unwrap();
  let path = std::env::args().nth(3).unwrap();
  let storage = Storage::open(path, StorageOptions::default()).unwrap();
  if mode == "write" {
    block_on(async {
      let mut config = SessionConfig::new("compat");
      config.stream = false;
      let mut session = Session::create(storage.clone(), "compat", config).unwrap();
      session.set_metadata(json!({"preserved":true})).unwrap();
      enqueue(&session, user_message("persisted"));
      let model = Script::new(vec![
        response(vec![call("compat-tool")], StopReason::ToolUse),
        response(vec![], StopReason::Stop),
      ]);
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .await
        .unwrap();
    });
  } else {
    let session = Session::load(storage.clone(), "compat").unwrap();
    assert_eq!(session.get_metadata(), &json!({"preserved":true}));
    assert_eq!(session.build_request().unwrap().conversation.len(), 3);
    assert_eq!(read_all(session.reader().get_entries()).len(), 3);
    assert!(!read_all(session.reader().get_history()).is_empty());
    assert!(!read_all(session.reader().get_events()).is_empty());
    assert_eq!(read_all(session.reader().get_generations()).len(), 2);
    assert_eq!(read_all(session.reader().get_model_calls()).len(), 2);
    assert_eq!(read_all(session.reader().get_message_queue()).len(), 1);
  }
}

struct UpstreamCompactModel {
  requests: Mutex<Vec<Request>>,
  compacted: Mutex<Vec<Vec<Message>>>,
  fail: bool,
  pending: bool,
  empty: bool,
  oversize: bool,
  count_error: bool,
  invalid_protocol: bool,
  reject_first: bool,
  reject_all: bool,
  input_usage: u64,
}
impl Default for UpstreamCompactModel {
  fn default() -> Self {
    Self {
      requests: Mutex::new(vec![]),
      compacted: Mutex::new(vec![]),
      fail: false,
      pending: false,
      empty: false,
      oversize: false,
      count_error: false,
      invalid_protocol: false,
      reject_first: false,
      reject_all: false,
      input_usage: 20,
    }
  }
}
impl ModelCaller for UpstreamCompactModel {
  type Stream = Events;
  fn supports_upstream_compaction(&self) -> bool {
    true
  }
  fn get_model_use_protocol(&self) -> Option<wish_core::protocol::model_use::ModelUseProtocol> {
    if self.invalid_protocol {
      return Some(wish_core::protocol::model_use::ModelUseProtocol::GoogleGenerateContent);
    }
    Some(wish_core::protocol::model_use::ModelUseProtocol::OpenAiResponses(Default::default()))
  }
  async fn compact_upstream(
    &self,
    request: &wish_core::protocol::upstream_compaction::UpstreamCompactionRequest,
  ) -> Result<wish_core::protocol::upstream_compaction::UpstreamCompaction, Error> {
    self.compacted.lock().unwrap().push(request.conversation.clone());
    if self.pending {
      std::future::pending::<()>().await;
    }
    if self.fail {
      return Err(Error::Build("upstream compact failed".into()));
    }
    let mut conversation: Vec<_> = request
      .conversation
      .iter()
      .filter(|message| !matches!(message, Message::UpstreamCompaction { .. }))
      .cloned()
      .collect(); // Echoed messages must not be duplicated.
    if !self.empty {
      conversation.push(Message::UpstreamCompaction {
        metadata: json!({"opaque":true}),
        id: Some("cmp_1".into()),
        encrypted_content: "verbatim-ciphertext".into(),
      });
    }
    Ok(wish_core::protocol::upstream_compaction::UpstreamCompaction {
      conversation,
      usage: Usage { input_tokens: Some(200), output_tokens: Some(10), ..Default::default() },
      account_state: None,
      warnings: vec![],
    })
  }
  async fn count_tokens(
    &self,
    request: &Request,
  ) -> Result<Option<wish_core::protocol::TokenCount>, Error> {
    if self.count_error {
      return Err(Error::Build("count failed".into()));
    }
    assert_eq!(request.conversation.len(), 3);
    Ok(Some(wish_core::protocol::TokenCount {
      input_tokens: if self.oversize { 999 } else { 30 },
      cached_input_tokens: None,
    }))
  }
  async fn call(&self, request: &Request) -> Result<CallResponse<Events>, Error> {
    let mut requests = self.requests.lock().unwrap();
    requests.push(request.clone());
    if self.reject_all || self.reject_first && requests.len() == 1 {
      return Err(Error::Upstream {
        status: Some(400),
        code: Some("context_length_exceeded".into()),
        message: "too long".into(),
        retry_after_ms: None,
      });
    }
    // Local summarization would be an extra call with the summary prompt instead of this context.
    assert!(matches!(request.conversation.first(), Some(Message::System { .. })));
    Ok(text_response("answer", StopReason::Stop, self.input_usage, 1))
  }
}
fn upstream_compaction_replaces_whole_context() {
  block_on(async {
    let model = UpstreamCompactModel::default();
    let mut session = compact_session();
    let original = session.build_request().unwrap();
    let ids = active_entries(&session);
    let standby = session.get_standby_generation().unwrap().id;
    // Switching a session from local compaction must clear its earlier prepared standby.
    session.prepare_standby_generation([ids[0], ids[1]]).unwrap();
    let result = wish_core::executor::compaction::compact(
      &model,
      &mut session,
      &ExecutionControl::new(),
      |_| {},
    )
    .await
    .unwrap();
    assert!(matches!(result, RunOutcome::Completed), "{result:?}");
    assert_eq!(
      serde_json::to_value(&model.compacted.lock().unwrap()[0]).unwrap(),
      serde_json::to_value(&original.conversation).unwrap()
    );
    let next = session.build_request().unwrap();
    assert_eq!(next.conversation.len(), 3);
    assert_eq!(
      serde_json::to_value(&next.conversation[0]).unwrap(),
      serde_json::to_value(&original.conversation[0]).unwrap()
    );
    let Message::Developer { metadata, fixed, content } = &next.conversation[2] else {
      panic!("compaction must append an internal continuation notice, not replay a user turn");
    };
    assert_eq!(metadata["source"], "wish_compaction_continuation");
    assert_eq!(metadata["last_user_message"], "recent");
    assert_eq!(*fixed, Some(false));
    let notice = serde_json::to_string(content).unwrap();
    assert!(notice.contains("Continue the existing task"));
    assert!(notice.contains("NOT a newly submitted message"));
    assert!(notice.contains("recent"));
    assert!(!next.conversation.iter().any(|message| matches!(message, Message::User { .. })));
    assert!(
      matches!(&next.conversation[1], Message::UpstreamCompaction { encrypted_content, metadata, .. } if encrypted_content == "verbatim-ciphertext" && metadata == &json!({"opaque":true}))
    );
    assert_eq!(active_entries(&session)[0], ids[0]);
    assert_ne!(active_entries(&session)[2], ids[3]);
    assert_eq!(serde_json::to_value(&session.reader().get_entry(ids[3]).unwrap().unwrap().message).unwrap(), serde_json::to_value(&original.conversation[3]).unwrap());
    assert_eq!(session.get_active_generation().unwrap().compaction_cursor, 2);
    assert_eq!(session.get_standby_generation().unwrap().id, standby);
    assert_eq!(session.reader().get_generation_entry_ids(standby).unwrap().len().unwrap(), 0);
    assert_eq!(session.reader().get_generations().len().unwrap(), 3);
    let calls = read_all(session.reader().get_model_calls());
    assert_eq!(calls.len(), 1);
    assert_eq!(
      calls[0].purpose,
      wish_core::session::statistics::ModelCallPurpose::UpstreamCompaction
    );
    assert_eq!(calls[0].usage.input_tokens, Some(200));
    assert_eq!(calls[0].input_entry_count, 5);
    assert!(calls[0].finished_at.is_some());
    // A subsequent pass compacts the existing opaque body too, never its echoed raw messages.
    let result = wish_core::executor::compaction::compact(
      &model,
      &mut session,
      &ExecutionControl::new(),
      |_| {},
    )
    .await
    .unwrap();
    assert!(
      model.compacted.lock().unwrap()[1]
        .iter()
        .any(|message| matches!(message, Message::UpstreamCompaction { .. }))
    );
    assert!(matches!(result, RunOutcome::Completed), "{result:?}");
    let repeated = session.build_request().unwrap();
    assert_eq!(repeated.conversation.len(), 3);
    assert!(matches!(&repeated.conversation[2], Message::Developer { metadata, .. }
      if metadata["last_user_message"] == "recent"));
    assert!(!repeated.conversation.iter().any(|message| matches!(message, Message::User { .. })));
  });
}
fn upstream_compaction_triggers_and_failures() {
  block_on(async {
    for input_usage in [20, 100] {
      let model = UpstreamCompactModel { input_usage, ..Default::default() };
      let mut session = compact_session();
      session.resume().unwrap();
      let result =
        wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
          .await
          .unwrap();
      assert!(matches!(result, RunOutcome::Completed), "{result:?}");
      assert_eq!(model.requests.lock().unwrap().len(), 1);
      assert!(model.compacted.lock().unwrap().is_empty(), "a finished reply never triggers a cutover");
      session.resume().unwrap();
      assert!(matches!(wish_core::executor::run(&model,&mut session,&Executor,&ExecutionControl::new(), |_|{}).await.unwrap(), RunOutcome::Completed));
      assert_eq!(model.compacted.lock().unwrap().len(), usize::from(input_usage == 100));
      assert_eq!(
        session
          .reader()
          .get_generation_entry_ids(session.get_standby_generation().unwrap().id)
          .unwrap()
          .len()
          .unwrap(),
        0
      );
      assert!(
        !read_all(session.reader().get_events())
          .iter()
          .any(|event| matches!(event, SessionEvent::CompactionSummaryStarted { .. }))
      );
    }
    let model = UpstreamCompactModel { reject_first: true, ..Default::default() };
    let mut session = compact_session();
    session.resume().unwrap();
    let result =
      wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {})
        .await
        .unwrap();
    assert!(matches!(result, RunOutcome::Completed), "{result:?}");
    assert_eq!(model.requests.lock().unwrap().len(), 2);
    assert_eq!(model.requests.lock().unwrap()[1].conversation.len(), 3);
    assert_eq!(model.compacted.lock().unwrap().len(), 1);
    for mode in ["failure", "empty", "oversize", "count_error", "invalid_protocol", "cancel"] {
      let model = UpstreamCompactModel {
        fail: mode == "failure",
        count_error: mode == "count_error",
        invalid_protocol: mode == "invalid_protocol",
        empty: mode == "empty",
        oversize: mode == "oversize",
        pending: mode == "cancel",
        ..Default::default()
      };
      let mut session = compact_session();
      let original = active_entries(&session);
      let control = ExecutionControl::new();
      let cancel = control.clone();
      if mode == "cancel" {
        tokio::spawn(async move {
          tokio::time::sleep(std::time::Duration::from_millis(10)).await;
          cancel.cancel();
        });
      }
      let result = wish_core::executor::compaction::compact(&model, &mut session, &control, |_| {})
        .await
        .unwrap();
      if mode == "cancel" {
        assert!(matches!(result, RunOutcome::Interrupted));
      } else {
        assert!(matches!(result, RunOutcome::Failed(_)), "{result:?}");
      }
      assert_eq!(active_entries(&session), original);
      assert_eq!(session.reader().get_generations().len().unwrap(), 2);
      assert!(model.requests.lock().unwrap().is_empty());
      assert!(session.get_state().is_stable());
    }
  });
}

fn instructions_past_the_leading_run_ride_as_user_input() {
  use wish_core::protocol::ContentBlock;
  use wish_core::protocol::model_use::request::{
    anthropic_messages, bedrock_converse, google_generate_content, google_interactions,
    mistral_conversations,
  };
  let notice = "A background shell execution reached a terminal state.";
  let request = Request {
    stream: false,
    model: "test".into(),
    conversation: vec![
      Message::System {
        metadata: json!(null),
        content: vec![ContentBlock::Text { text: "leading system".into() }],
      },
      user_message("task"),
      assistant("working"),
      Message::Developer {
        metadata: json!(null),
        fixed: Some(false),
        content: vec![ContentBlock::Text { text: notice.into() }],
      },
      Message::System {
        metadata: json!(null),
        content: vec![ContentBlock::Text { text: "late system".into() }],
      },
      user_message("next"),
    ],
    tools: vec![],
    tool_choice: None,
    max_output_tokens: Some(1024),
    reasoning: None,
    cache: None,
  };
  // Wires with alternating turns merge the late instructions into the user turn that follows.
  let text = |value: &str| json!({"type": "text", "text": value});
  let body =
    anthropic_messages::render(&request, anthropic_messages::MessagesApiCompatMode::Official)
      .unwrap();
  assert_eq!(body["system"], "leading system");
  assert_eq!(body["messages"].as_array().unwrap().len(), 3);
  assert_eq!(
    body["messages"][2],
    json!({"role": "user", "content": [
    text(notice), text("late system"), text("next")]})
  );
  let body = google_generate_content::render(&request).unwrap();
  assert_eq!(body["systemInstruction"]["parts"], json!([{"text": "leading system"}]));
  assert_eq!(body["contents"].as_array().unwrap().len(), 3);
  assert_eq!(
    body["contents"][2],
    json!({"role": "user", "parts": [
    {"text": notice}, {"text": "late system"}, {"text": "next"}]})
  );
  let body = bedrock_converse::render(&request).unwrap();
  assert_eq!(body["system"], json!([{"text": "leading system"}]));
  assert_eq!(body["messages"].as_array().unwrap().len(), 3);
  assert_eq!(
    body["messages"][2],
    json!({"role": "user", "content": [
    {"text": notice}, {"text": "late system"}, {"text": "next"}]})
  );
  // Step and entry wires keep each late instruction as its own user input, in place.
  let body = google_interactions::render(&request).unwrap();
  assert_eq!(body["system_instruction"], "leading system");
  let steps = body["input"].as_array().unwrap();
  assert_eq!(steps.len(), 5);
  assert_eq!(steps[2], json!({"type": "user_input", "content": [text(notice)]}));
  assert_eq!(steps[3], json!({"type": "user_input", "content": [text("late system")]}));
  let body = mistral_conversations::render(&request).unwrap();
  assert_eq!(body["instructions"], "leading system");
  let inputs = body["inputs"].as_array().unwrap();
  assert_eq!(inputs.len(), 5);
  assert_eq!((&inputs[2]["role"], &inputs[2]["content"]), (&json!("user"), &json!(notice)));
  assert_eq!((&inputs[3]["role"], &inputs[3]["content"]), (&json!("user"), &json!("late system")));
}

fn anthropic_drops_thinking_resumed_after_text() {
  use wish_core::protocol::ReasoningOpaqueKind;
  use wish_core::protocol::model_use::request::anthropic_messages::{
    MessagesApiCompatMode, render,
  };
  let thinking =
    |text: &str, signature: &str, kind: Option<ReasoningOpaqueKind>| Message::Reasoning {
      source_model: None,
      metadata: Default::default(),
      plaintext: text.into(),
      display: Some(text.into()),
      signature: signature.into(),
      ciphertext: String::new(),
      replay_item: None,
      opaque_kind: kind,
    };
  let signed = |text: &str, signature: &str| {
    thinking(text, signature, Some(ReasoningOpaqueKind::AnthropicSignature))
  };
  let result = |id: &str| Message::ToolResult {
    metadata: Default::default(),
    call_id: id.into(),
    name: "test".into(),
    content: json!({"done": true}),
  };
  let messages = |conversation| {
    let request = Request {
      stream: false,
      model: "test".into(),
      conversation,
      tools: vec![],
      tool_choice: None,
      max_output_tokens: Some(1024),
      reasoning: None,
      cache: None,
    };
    render(&request, MessagesApiCompatMode::Official).unwrap()["messages"].clone()
  };
  let text = |value: &str| json!({"type": "text", "text": value});
  let block = |value: &str, signature: &str| json!({"type": "thinking", "thinking": value, "signature": signature});
  let tool_use = |id: &str| json!({"type": "tool_use", "id": id, "name": "test", "input": {}});
  let tool_result =
    |id: &str| json!({"type": "tool_result", "tool_use_id": id, "content": "{\"done\":true}"});
  // A streamed continuation stores both segments of one response back to back: the turn keeps
  // the thinking it opened with, drops the resumed one and joins the text.
  assert_eq!(
    messages(vec![
      user_message("task"),
      signed("first thought", "sig-1"),
      assistant("first half, "),
      signed("second thought", "sig-2"),
      assistant("second half"),
      call("a"),
      result("a"),
    ]),
    json!([
      {"role": "user", "content": [text("task")]},
      {"role": "assistant", "content": [
        block("first thought", "sig-1"), text("first half, second half"), tool_use("a")]},
      {"role": "user", "content": [tool_result("a")]},
    ])
  );
  // A buffered capped reply keeps no opaque reasoning, so the resumed thinking is the only one
  // and moves to the front of the turn.
  assert_eq!(
    messages(vec![
      user_message("task"),
      assistant("first half, "),
      signed("second thought", "sig-2"),
      assistant("second half"),
      call("a"),
      result("a"),
    ]),
    json!([
      {"role": "user", "content": [text("task")]},
      {"role": "assistant", "content": [
        block("second thought", "sig-2"), text("first half, second half"), tool_use("a")]},
      {"role": "user", "content": [tool_result("a")]},
    ])
  );
  // Without thinking the segments' text still joins.
  assert_eq!(
    messages(vec![user_message("task"), assistant("first half, "), assistant("second half")]),
    json!([
      {"role": "user", "content": [text("task")]},
      {"role": "assistant", "content": [text("first half, second half")]},
    ])
  );
  // Foreign thinking that renders nothing is skipped, thinking between tool calls is dropped
  // once the turn opened with thinking, and text never joins across a tool call.
  assert_eq!(
    messages(vec![
      user_message("task"),
      signed("first thought", "sig-1"),
      assistant("text"),
      thinking("foreign", "google-sig", Some(ReasoningOpaqueKind::GoogleSignature)),
      call("a"),
      thinking("unsigned", "", None),
      call("b"),
      assistant("after"),
      result("a"),
      result("b"),
    ]),
    json!([
      {"role": "user", "content": [text("task")]},
      {"role": "assistant", "content": [
        block("first thought", "sig-1"), text("text"), tool_use("a"), tool_use("b"),
        text("after")]},
      {"role": "user", "content": [tool_result("a"), tool_result("b")]},
    ])
  );
}

struct PendingTool;
impl ToolExecutor for PendingTool {
  async fn execute(&self, _: &ToolCall, _: &ExecutionControl) -> ToolOutcome {
    std::future::pending().await
  }
}
fn settling_a_crashed_tool_batch_reports_started_tools_unknown() {
  use futures_util::FutureExt;
  use wish_core::storage::{Storage, StorageOptions};
  block_on(async {
    let storage = Storage::open_in_memory(StorageOptions::default()).unwrap();
    let mut config = SessionConfig::new("test");
    config.stream = false;
    config.run.tools = ToolMode::Serial;
    config.tools.push(Tool {
      name: "test".into(),
      description: String::new(),
      input_schema: json!({}),
    });
    let mut session = Session::create(storage.clone(), "crashed", config).unwrap();
    enqueue(&session, user_message("start"));
    let model = Script::new(vec![response(vec![call("a"), call("b")], StopReason::ToolUse)]);
    // The process dies while the first of two serial tools is running.
    assert!(
      wish_core::executor::run(
        &model,
        &mut session,
        &PendingTool,
        &ExecutionControl::new(),
        |_| {}
      )
      .now_or_never()
      .is_none()
    );
    drop(session);
    let mut session = Session::load(storage, "crashed").unwrap();
    assert!(matches!(session.get_state(), SessionState::ExecutingTools { .. }));
    session.settle_interrupted().unwrap();
    let results: Vec<_> = session
      .build_request()
      .unwrap()
      .conversation
      .into_iter()
      .filter_map(|message| match message {
        Message::ToolResult { call_id, content, .. } => Some((call_id, content["status"].clone())),
        _ => None,
      })
      .collect();
    assert_eq!(results, vec![("a".into(), json!("unknown")), ("b".into(), json!("cancelled"))]);
    assert!(matches!(session.get_state(), SessionState::Suspended { .. }));
    let events = read_all(session.reader().get_events());
    let outcome = events.into_iter().rev().find_map(|event| match event {
      SessionEvent::Finished(outcome) => Some(outcome),
      _ => None,
    });
    assert!(matches!(outcome, Some(RunOutcome::ToolOutcomeUnknown)), "{outcome:?}");
  });
}

/// A standby summary request: the conversation call's prompt followed by the summary instruction,
/// and on a continuation the partial summary and the continuation prompt after that.
fn is_summary_request(request: &Request) -> bool {
  request.conversation.iter().any(|message| {
    matches!(message, Message::User { content, .. } if content.iter().any(|block| matches!(block,
      wish_core::protocol::ContentBlock::Text { text }
        if text.starts_with("Produce compact replacement context for one span"))))
  })
}

struct CappedSummaryModel {
  summaries: Mutex<VecDeque<CallResponse<Events>>>,
  summary_requests: Mutex<Vec<Request>>,
  main_requests: Mutex<Vec<Request>>,
}
impl ModelCaller for CappedSummaryModel {
  type Stream = Events;
  fn get_model_use_protocol(&self) -> Option<wish_core::protocol::model_use::ModelUseProtocol> {
    Some(wish_core::protocol::model_use::ModelUseProtocol::GoogleGenerateContent)
  }
  async fn count_tokens(
    &self,
    request: &Request,
  ) -> Result<Option<wish_core::protocol::TokenCount>, Error> {
    Ok(Some(wish_core::protocol::TokenCount {
      input_tokens: request.conversation.len() as u64 * 10,
      cached_input_tokens: None,
    }))
  }
  async fn call(&self, request: &Request) -> Result<CallResponse<Events>, Error> {
    let summary = is_summary_request(request);
    if !summary {
      self.main_requests.lock().unwrap().push(request.clone());
      return Ok(text_response("answer", StopReason::Stop, 20, 1));
    }
    self.summary_requests.lock().unwrap().push(request.clone());
    Ok(self.summaries.lock().unwrap().pop_front().expect("unexpected summary call"))
  }
}
fn cutover_summary_continues_its_output_limit() {
  use wish_core::protocol::ContentBlock;
  block_on(async {
    let usage = Usage { input_tokens: Some(10), output_tokens: Some(1), ..Default::default() };
    for streaming in [false, true] {
      let summaries = if streaming {
        [
          text_stream("first half, ", Some(StopReason::MaxOutputLengthExceeded), usage),
          text_stream("second half", Some(StopReason::Stop), usage),
        ]
      } else {
        [
          text_response("first half, ", StopReason::MaxOutputLengthExceeded, 10, 1),
          text_response("second half", StopReason::Stop, 10, 1),
        ]
      };
      let model = CappedSummaryModel {
        summaries: Mutex::new(summaries.into()),
        summary_requests: Mutex::new(vec![]),
        main_requests: Mutex::new(vec![]),
      };
      let mut session = compact_session();
      let mut config = session.get_config().clone();
      config.compaction.as_mut().unwrap().segment_tokens = 1;
      config.compaction.as_mut().unwrap().target_tokens = 60;
      session.set_config(config).unwrap();
      session.resume().unwrap();
      assert!(matches!(wish_core::executor::run(
        &model, &mut session, &Executor, &ExecutionControl::new(), |_| {}
      ).await.unwrap(), RunOutcome::Completed));
      assert!(model.summary_requests.lock().unwrap().is_empty());
      let result = wish_core::executor::compaction::compact(&model, &mut session, &ExecutionControl::new(), |_| {}).await.unwrap();
      assert!(matches!(result, RunOutcome::Completed), "{result:?}");
      let events = read_all(session.reader().get_events());
      assert!(
        !events.iter().any(|event| matches!(event, SessionEvent::CompactionSummaryFailed { .. }))
      );
      let entry = events
        .iter()
        .find_map(|event| match event {
          SessionEvent::CompactionSummary { entry, .. } => Some(*entry),
          _ => None,
        })
        .expect("summary committed");
      let texts = |message: &Message| match message {
        Message::User { content, .. } | Message::Assistant { content, .. } => content
          .iter()
          .map(|block| match block {
            ContentBlock::Text { text } => text.clone(),
            ContentBlock::Image { .. } | ContentBlock::ImageRef { .. } => "<image>".into(),
            ContentBlock::Media { .. } | ContentBlock::MediaRef { .. } => "<media>".into(),
          })
          .collect::<Vec<_>>(),
        other => panic!("unexpected message {other:?}"),
      };
      let summary = session.reader().get_entries().get(entry.0 as u64).unwrap().unwrap();
      assert!(matches!(summary.message, Message::User { .. }), "{:?}", summary.message);
      assert_eq!(texts(&summary.message), ["first half, ", "second half"]);
      let requests = model.summary_requests.lock().unwrap();
      assert_eq!(requests.len(), 2);
      // The summary repeats the conversation call's request, tools, reasoning and caching included,
      // and adds its instruction while disabling tool selection for this text-only call.
      let main = model.main_requests.lock().unwrap();
      assert!(!main[0].tools.is_empty());
      let mut repeated = requests[0].clone();
      let instruction = repeated.conversation.pop().unwrap();
      assert!(texts(&instruction)[0].contains("\"old\""), "{:?}", texts(&instruction));
      let mut expected = main[0].clone();
      expected.stream = repeated.stream;
      expected.tool_choice = Some(wish_core::protocol::ToolChoice::None);
      assert_eq!(
        serde_json::to_value(&repeated).unwrap(),
        serde_json::to_value(&expected).unwrap()
      );
      let resumed = &requests[1].conversation;
      assert!(matches!(resumed[resumed.len() - 2], Message::Assistant { .. }));
      assert_eq!(texts(&resumed[resumed.len() - 2]), ["first half, "]);
      assert!(matches!(resumed.last(), Some(Message::User { .. })));
      assert!(
        texts(resumed.last().unwrap())[0]
          .starts_with("Your previous response reached its output limit.")
      );
    }
  });
}

/// A local upstream whose first connection reads the request and never sends a response head;
/// every later one answers at once, streamed or buffered as the request asks. Returns its base URL
/// and the number of connections it accepted.
fn stalling_upstream() -> (String, std::sync::Arc<std::sync::atomic::AtomicUsize>) {
  delayed_head_upstream(None)
}

fn delayed_head_upstream(first_delay: Option<std::time::Duration>) -> (String, std::sync::Arc<std::sync::atomic::AtomicUsize>) {
  use std::io::{BufRead, BufReader, Read, Write};
  use std::sync::{
    Arc,
    atomic::{AtomicUsize, Ordering},
  };
  let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
  let base_url = format!("http://{}", listener.local_addr().unwrap());
  let accepted = Arc::new(AtomicUsize::new(0));
  let counter = accepted.clone();
  std::thread::spawn(move || {
    for connection in listener.incoming() {
      let Ok(connection) = connection else { continue };
      let number = counter.fetch_add(1, Ordering::SeqCst);
      std::thread::spawn(move || {
        let mut reader = BufReader::new(connection);
        let mut length = 0;
        loop {
          let mut line = String::new();
          if reader.read_line(&mut line).unwrap_or(0) == 0 {
            return;
          }
          if line == "\r\n" {
            break;
          }
          if let Some(value) = line.to_ascii_lowercase().strip_prefix("content-length:") {
            length = value.trim().parse().unwrap();
          }
        }
        let mut body = vec![0; length];
        reader.read_exact(&mut body).unwrap();
        if number == 0 {
          match first_delay {
            Some(delay) => std::thread::sleep(delay),
            None => {
              // Admitted and stuck: the connection stays open without a response head.
              std::thread::sleep(std::time::Duration::from_secs(3));
              return;
            }
          }
        }
        let request: serde_json::Value = serde_json::from_slice(&body).unwrap();
        let reply = if request["stream"] == true {
          let chunk =
            json!({"choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":"stop"}]});
          format!(
            "HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\nconnection: close\r\n\r\n\
             data: {chunk}\n\ndata: [DONE]\n\n"
          )
        } else {
          let body = json!({"choices":[{"index":0,"message":{"role":"assistant","content":"hello"},
            "finish_reason":"stop"}]})
          .to_string();
          format!(
            "HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: {}\r\n\
             connection: close\r\n\r\n{body}",
            body.len()
          )
        };
        let _ = reader.into_inner().write_all(reply.as_bytes());
      });
    }
  });
  (base_url, accepted)
}

fn deferred_stream_headers_wait_without_replaying() {
  use std::{sync::atomic::Ordering, time::Duration};
  use wish_core::protocol::{attempt::Limits, endpoint::{AuthScheme, Endpoint}, model_use::ModelUseProtocol};
  use wish_core::transport::{Proxy, ReqwestTransport};
  let client = |base: &str, total: Duration| {
    let transport = ReqwestTransport::new(Limits {
      first_byte: Duration::from_millis(100), total, ..Default::default()
    }, Proxy::Disabled).unwrap()
      .with_deferred_stream_headers(Duration::from_millis(1000));
    wish_core::client::Client::new(ModelUseProtocol::OpenAiChat(Default::default()),
      Endpoint::new(base, "/v1/chat/completions", AuthScheme::None).unwrap(), transport)
  };
  let request = |stream| Request {
    stream, model: "test".into(), conversation: vec![user_message("hi")],
    tools: vec![], tool_choice: None, max_output_tokens: None, reasoning: None, cache: None,
  };
  tokio::runtime::Builder::new_current_thread().enable_all().build().unwrap().block_on(async {
    // A head beyond the ordinary deadline succeeds without a second generation request.
    let (base, accepted) = delayed_head_upstream(Some(Duration::from_millis(300)));
    let CallResponse::Stream(mut stream) = client(&base, Duration::from_secs(5))
      .call(&request(true)).await.unwrap() else { panic!("expected a stream") };
    let mut accumulator = stream.create_accumulator();
    while let Some(event) = stream.next().await.unwrap() { accumulator.feed(event).unwrap(); }
    assert!(matches!(accumulator.finish().unwrap().messages.as_slice(), [Message::Assistant { .. }]));
    assert_eq!(accepted.load(Ordering::SeqCst), 1);
    // Neither a missing head nor the total ceiling authorizes blind generation replay.
    for total in [Duration::from_secs(5), Duration::from_millis(150)] {
      let (base, accepted) = stalling_upstream();
      let error = match client(&base, total).call(&request(true)).await {
        Err(error) => error, Ok(_) => panic!("a stalled stream must fail"),
      };
      assert!(matches!(error, Error::Transport(ref failure)
        if !failure.retryable && failure.message.starts_with("await headers")), "{error:?}");
      assert_eq!(accepted.load(Ordering::SeqCst), 1);
    }
    // Auxiliary/buffered requests retain their original short head deadline.
    let (base, accepted) = delayed_head_upstream(Some(Duration::from_millis(300)));
    assert!(client(&base, Duration::from_secs(5)).call(&request(false)).await.is_err());
    assert_eq!(accepted.load(Ordering::SeqCst), 1);
  });
}
fn missing_reply_head_never_replays_a_model_submission() {
  use std::sync::atomic::Ordering;
  use wish_core::protocol::{
    attempt::Limits,
    endpoint::{AuthScheme, Credentials, Endpoint},
    model_use::ModelUseProtocol,
  };
  use wish_core::transport::{Proxy, ReqwestTransport};
  let client = |base_url: &str| {
    let limits = Limits { first_byte: std::time::Duration::from_millis(300), ..Default::default() };
    wish_core::client::Client::new(
      ModelUseProtocol::OpenAiChat(Default::default()),
      Endpoint::new(base_url, "/v1/chat/completions", AuthScheme::Bearer(None)).unwrap(),
      ReqwestTransport::new(limits, Proxy::Disabled).unwrap(),
    )
    .with_credentials(Credentials::from_api_key("test"))
  };
  let request = |stream: bool| Request {
    stream,
    model: "test".into(),
    conversation: vec![user_message("hi")],
    tools: vec![],
    tool_choice: None,
    max_output_tokens: None,
    reasoning: None,
    cache: None,
  };
  tokio::runtime::Builder::new_current_thread().enable_all().build().unwrap().block_on(async {
    for stream in [true, false] {
      let (base_url, accepted) = stalling_upstream();
      let error = match client(&base_url).call(&request(stream)).await {
        Err(error) => error,
        Ok(_) => panic!("a model submission without a receipt must not replay"),
      };
      assert!(matches!(&error, Error::Transport(failure)
        if !failure.retryable && failure.message.starts_with("await headers")), "{error:?}");
      assert_eq!(accepted.load(Ordering::SeqCst), 1);
    }
  });
}

fn responses_phase_history_and_compaction() {
  use wish_core::protocol::model_use::{catalog::parse_protocol, response::openai_responses};
  use wish_core::protocol::upstream_compaction::{self as compact, UpstreamCompactionRequest};

  let legacy = json!({"Assistant": {"content": [{"Text": {"text": "legacy answer"}}]}});
  let old: Message = serde_json::from_value(legacy.clone()).unwrap();
  assert_eq!(serde_json::to_value(&old).unwrap(), legacy);
  let mut request = Request {
    model: "test".into(), stream: false, tools: vec![], tool_choice: None,
    conversation: vec![user_message("task"), old], max_output_tokens: Some(128), reasoning: None, cache: None,
  };
  let mut items: Vec<_> = ["commentary", "partial_answer", "future_phase"].into_iter().map(|phase|
    json!({"type":"message","role":"assistant","phase":phase,"content":[{"type":"output_text","text":phase}]})).collect();
  items.push(json!({"type":"message","role":"assistant","phase":"final_answer","content":[]}));

  let body = json!({"status":"completed","output":items});
  request.conversation.extend(openai_responses::decode(&body).unwrap().messages);
  let platform = parse_protocol("openai_responses").unwrap();
  let rendered = platform.render(&request).unwrap();
  assert!(rendered["input"][1].get("phase").is_none());
  assert_eq!(rendered["input"].as_array().unwrap()[2..], items);
  for protocol in ["openai_chat", "anthropic_messages", "google_generate_content"] {
    let output = parse_protocol(protocol).unwrap().render(&request).unwrap();
    assert!(!output.to_string().contains("\"phase\":"), "{protocol}: {output}");
  }
  let compacted = compact::response::openai_responses::decode(&body).unwrap();
  let compact_request = UpstreamCompactionRequest {
    model: request.model, conversation: compacted.conversation, tools: vec![], tool_choice: None,
    reasoning: None, cache: None,
  };
  let replayed = compact::request::openai_responses::render(&compact_request, Default::default()).unwrap();
  assert_eq!(replayed["input"], json!(items));
}

fn responses_end_turn_and_tools() {
  use wish_core::protocol::{StopReason, model_use::response::openai_responses};
  let tool = json!({"type":"function_call","call_id":"call","name":"shell","arguments":"{}"});
  for (body, reason) in [
    (json!({"status":"completed","end_turn":false}), StopReason::Continue),
    (json!({"status":"completed","end_turn":true}), StopReason::Stop),
    (json!({"status":"completed"}), StopReason::Stop),
    (json!({"status":"completed","end_turn":false,"output":[tool]}), StopReason::ToolUse),
    (json!({"status":"incomplete","end_turn":false,"incomplete_details":{"reason":"max_output_tokens"}}),
     StopReason::MaxOutputLengthExceeded),
  ] {
    assert_eq!(openai_responses::decode(&body).unwrap().stop_reason, reason);
  }
}

// Mirrors Codex's parallel calls: added -> arguments.done -> item.done, with no deltas.
fn responses_argument_snapshots() {
  use wish_core::protocol::model_use::stream::openai_responses::Decoder;
  for source in ["done", "item", "added", "delta", "partial", "terminal"] {
    let mut decoder = StreamDecoder::OpenAiResponses(Decoder::new());
    let mut accumulator = StreamAccumulator::default();
    let mut snapshots = Vec::new();
    let mut feed = |value: serde_json::Value| {
      for event in decoder.feed(None, &value.to_string()).unwrap() {
        accumulator.feed(event).unwrap();
      }
    };
    for (index, command) in ["printf alpha", "printf beta"].iter().enumerate() {
      let id = format!("fc_{index}");
      let arguments = json!({"command": command, "edit": [], "check_diff": false, "timeout": 10}).to_string();
      let mut item = json!({"id": id, "call_id": format!("call_{index}"), "type": "function_call",
        "name": "shell", "status": "in_progress", "arguments": if source == "added" {&arguments} else {""}});
      feed(json!({"type": "response.output_item.added", "item": item}));
      if source == "delta" || source == "partial" {
        let prefix = if source == "partial" {&arguments[..8]} else {&arguments};
        feed(json!({"type": "response.function_call_arguments.delta", "item_id": id, "delta": prefix}));
      }
      if source != "item" && source != "terminal" {
        feed(json!({"type": "response.function_call_arguments.done", "item_id": id, "arguments": arguments}));
      }
      item["arguments"] = json!(arguments);
      item["status"] = json!("completed");
      if source != "terminal" {
        feed(json!({"type": "response.output_item.done", "item": item}));
      }
      snapshots.push(item);
    }
    feed(json!({"type": "response.completed", "response": {"status": "completed", "output": snapshots}}));
    let response = accumulator.finish().unwrap();
    let calls: Vec<_> = response.messages.iter().filter_map(|message| {
      if let Message::ToolUse {name, arguments, ..} = message { Some((name, arguments)) } else {None}
    }).collect();
    assert_eq!(calls.len(), 2, "{source}");
    for (index, command) in ["printf alpha", "printf beta"].iter().enumerate() {
      assert_eq!(calls[index].0, "shell");
      assert_eq!(calls[index].1["command"], *command, "{source}");
    }
  }
  let mut decoder = StreamDecoder::OpenAiResponses(Decoder::new());
  for value in [
    json!({"type": "response.output_item.added", "item": {"id": "fc", "type": "function_call", "name": "shell"}}),
    json!({"type": "response.function_call_arguments.delta", "item_id": "fc", "delta": "{\"command\":\"alpha\"}"}),
  ] { decoder.feed(None, &value.to_string()).unwrap(); }
  let conflict = json!({"type": "response.function_call_arguments.done", "item_id": "fc", "arguments": "{\"command\":\"beta\"}"});
  assert!(decoder.feed(None, &conflict.to_string()).is_err());
}

fn persistent_context_rejection_is_bounded() {
  block_on(async {
    let model = UpstreamCompactModel { reject_all: true, ..Default::default() };
    let mut session = compact_session();
    session.resume().unwrap();
    let outcome = wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {}).await.unwrap();
    assert!(matches!(outcome, RunOutcome::Failed(ref error) if error.is_context_length_exceeded()), "{outcome:?}");
    assert_eq!(model.requests.lock().unwrap().len(), 2);
    assert_eq!(model.compacted.lock().unwrap().len(), 1);
    assert!(matches!(session.get_state(), SessionState::Suspended { .. }));
  });
}
fn parallel_queue_is_not_started_before_admission() {
  use futures_util::FutureExt;
  block_on(async {
    let model = Script::new(vec![response((0..20).map(|index| call(&format!("call-{index}"))).collect(), StopReason::ToolUse)]);
    let mut session = context();
    assert!(wish_core::executor::run(&model, &mut session, &PendingTool, &ExecutionControl::new(), |_| {}).now_or_never().is_none());
    let started = read_all(session.reader().get_events()).iter().filter(|event| matches!(event, SessionEvent::ToolStarted { .. })).count();
    assert_eq!(started, 8, "only admitted work may have external effects");
    session.settle_interrupted().unwrap();
    let outcomes:Vec<_> = session.build_request().unwrap().conversation.into_iter().filter_map(|message| match message {
      Message::ToolResult { content, .. } => Some(content["status"].clone()), _ => None,
    }).collect();
    assert_eq!(outcomes.iter().filter(|status| **status == "unknown").count(), 8);
    assert_eq!(outcomes.iter().filter(|status| **status == "cancelled").count(), 12);
  });
}
fn storage_removal_keeps_unique_positions_and_rollback() {
  use wish_core::storage::{Storage, StorageOptions, StorageError};
  let storage = Storage::open_in_memory(StorageOptions::default()).unwrap();
  let list = storage.transaction(|tx| {
    let list = wish_core::storage::ListId("review-list".into());
    tx.create_list::<u64>(&list)?;
    for item in 0..1000 { tx.append_item(&list, &item)?; }
    Ok::<_, StorageError>(list)
  }).unwrap();
  assert_eq!(read_all(storage.open_list::<u64>(&list)), (0..1000).collect::<Vec<_>>());
  let _:Result<(), StorageError> = storage.transaction({ let list=list.clone(); move |tx| {
    tx.remove_item::<u64>(&list, 0)?; Err(StorageError::InvalidRange)
  }});
  assert_eq!(storage.open_list::<u64>(&list).len().unwrap(), 1000);
  assert_eq!(read_all(storage.open_list::<u64>(&list)), (0..1000).collect::<Vec<_>>());
  storage.transaction({ let list=list.clone(); move |tx| { tx.remove_item::<u64>(&list, 500)?; tx.remove_item::<u64>(&list, 0)?; tx.remove_item::<u64>(&list, 997)?; Ok::<_, StorageError>(()) }}).unwrap();
  let actual:Vec<_> = read_all(storage.open_list::<u64>(&list));
  let expected:Vec<_> = (1..999).filter(|value| *value != 500).collect();
  assert_eq!(actual, expected);
}
fn compaction_boundary_count_is_bounded() {
  block_on(async {
    let model = CompactModel::new(false, true);
    let mut session = compact_session();
    session.import_history((0..100).flat_map(|_| [(user_message("old"), EntryOrigin::Imported), (assistant("answer"), EntryOrigin::Imported)]).collect()).unwrap();
    let result = wish_core::executor::compaction::compact(&model, &mut session, &ExecutionControl::new(), |_| {}).await.unwrap();
    assert!(matches!(result, RunOutcome::Completed), "{result:?}");
    assert!(model.counts.lock().unwrap().len() <= 8, "count endpoint budget must not grow with history boundaries");
    let messages=session.build_request().unwrap().conversation;
    assert!(matches!(&messages[1],Message::Developer{metadata,..} if metadata["source"] == "wish_compaction_notice"));
    assert!(messages.len() - 1 <= 3); // the durable marker follows provider measurement
  });
}

fn continuation_preserves_pinned_instructions_on_turn_wires() {
  use wish_core::protocol::ContentBlock;
  use wish_core::protocol::model_use::request::{anthropic_messages, bedrock_converse,
    google_generate_content, google_interactions, mistral_conversations};
  let instruction = |text: &str, fixed| Message::Developer {
    metadata: json!(null), fixed: Some(fixed),
    content: vec![ContentBlock::Text { text: text.into() }],
  };
  for late_fixed in [false, true] {
    for assistant_tail in [false, true] {
      let mut conversation = vec![instruction("PINNED_A", true), instruction("CONTINUE_HERE", false)];
      if late_fixed { conversation.push(instruction("PINNED_B", true)); }
      if assistant_tail { conversation.push(assistant("RETAINED_ANSWER")); }
      let request = Request { stream: false, model: "test".into(), conversation,
        tools: vec![], tool_choice: None, max_output_tokens: Some(1024), reasoning: None, cache: None };
      let bodies = [
        (google_generate_content::render(&request).unwrap(), "systemInstruction", "contents"),
        (google_interactions::render(&request).unwrap(), "system_instruction", "input"),
        (mistral_conversations::render(&request).unwrap(), "instructions", "inputs"),
        (bedrock_converse::render(&request).unwrap(), "system", "messages"),
        (anthropic_messages::render(&request, anthropic_messages::MessagesApiCompatMode::Official).unwrap(), "system", "messages"),
      ];
      for (body, system, turns) in bodies {
        let system = body[system].to_string();
        let inputs = body[turns].as_array().unwrap();
        assert!(system.contains("PINNED_A"));
        assert_eq!(system.contains("PINNED_B"), late_fixed);
        assert!(!system.contains("CONTINUE_HERE"));
        assert!(inputs[0].to_string().contains("CONTINUE_HERE"));
        assert!(!serde_json::to_string(inputs).unwrap().contains("PINNED_"));
        assert_eq!(inputs.len(), if assistant_tail {2} else {1});
        if assistant_tail { assert!(inputs[1].to_string().contains("RETAINED_ANSWER")); }
        assert_eq!(body.to_string().matches("CONTINUE_HERE").count(), 1);
      }
    }
  }
}

fn summary_tool_constraints_on_turn_protocols() {
  use wish_core::protocol::model_use::ModelUseProtocol;
  use wish_core::protocol::model_use::mode::MessagesApiCompatMode as Messages;
  block_on(async {
    for protocol in [ModelUseProtocol::AnthropicMessages(Messages::Official), ModelUseProtocol::AnthropicMessages(Messages::Zai), ModelUseProtocol::BedrockConverse] {
      for tools in [true, false] {
        let mut model=CompactModel::new(false,true); model.protocol=protocol;
        model.summary_tools_if_allowed=true; model.input_usage=1000;
        let base=compact_session(); let mut req=base.build_request().unwrap(); req.max_output_tokens=Some(1024);
        req.conversation.splice(2..2,[call("history-tool"),Message::ToolResult{metadata:Default::default(),call_id:"history-tool".into(),name:"test".into(),content:json!({"status":"success","output":"INTERNAL_FULL_RESULT","model_value":{"status":"success","output":{"fact":"kept fact"}}})}]);
        if !tools { req.tools.clear(); req.tool_choice=None; }
        let mut session=session_from(req);let mut config=session.get_config().clone();config.compaction=base.get_config().compaction.clone();config.compaction.as_mut().unwrap().target_tokens=60;config.compaction.as_mut().unwrap().trigger_tokens=100;session.set_config(config).unwrap();
        session.resume().unwrap();
        let outcome=wish_core::executor::run(&model,&mut session,&Executor,&ExecutionControl::new(), |_|{}).await.unwrap();
        assert!(matches!(outcome,RunOutcome::Completed),"{protocol:?}: {outcome:?}");
        session.resume().unwrap();
        assert!(matches!(wish_core::executor::run(&model,&mut session,&Executor,&ExecutionControl::new(), |_|{}).await.unwrap(), RunOutcome::Completed));
        let calls=model.requests.lock().unwrap();
        let requests: Vec<_>=calls.iter().filter(|r|is_summary_request(r)).collect();
        assert!(!requests.is_empty());
        for request in requests.iter() {
          let wire=protocol.render(request).unwrap();
          assert!(!wire.to_string().contains("INTERNAL_FULL_RESULT"));
          if !matches!(protocol,ModelUseProtocol::AnthropicMessages(Messages::Official)) {
            assert!(request.tools.is_empty()); assert!(request.tool_choice.is_none());
            assert!(!request.conversation.iter().any(|m|matches!(m,Message::ToolUse{..}|Message::ToolResult{..})));

            assert!(wire.get("toolConfig").is_none());
            assert!(wire.get("tools").is_none() && wire.get("tool_choice").is_none());
          } else if tools { assert_eq!(wire["tool_choice"]["type"],"none"); assert!(!request.tools.is_empty()); }
          else { assert!(request.tool_choice.is_none()); assert!(wire.get("tool_choice").is_none()); }
        }
      }
    }
  });
}
fn summary_failure_boundaries() {
  block_on(async {
    for kind in ["output-limit","empty","whitespace","reasoning"] {
      let summaries:VecDeque<_>=if kind=="output-limit" {
        (0..8).map(|_|text_response("partial",StopReason::MaxOutputLengthExceeded,10,1)).collect()
      } else if kind=="reasoning" {
        [CallResponse::Complete(Box::new(response(vec![Message::Reasoning{source_model:None,metadata:Default::default(),plaintext:"private".into(),display:None,signature:String::new(),ciphertext:String::new(),replay_item:None,opaque_kind:None}],StopReason::Stop).unwrap()))].into()
      } else { [text_response(if kind=="empty" {""} else {"  \n "},StopReason::Stop,10,1)].into() };
      let model=CappedSummaryModel{summaries:Mutex::new(summaries),summary_requests:Mutex::new(vec![]),main_requests:Mutex::new(vec![])};
      let mut session=compact_session();
      let mut config = session.get_config().clone();
      config.compaction.as_mut().unwrap().segment_tokens = 1;
      session.set_config(config).unwrap();
      session.resume().unwrap();
      assert!(matches!(wish_core::executor::run(
        &model, &mut session, &Executor, &ExecutionControl::new(), |_| {}
      ).await.unwrap(), RunOutcome::Completed));
      let before = active_entries(&session);
      let outcome=wish_core::executor::compaction::compact(&model,&mut session,&ExecutionControl::new(), |_|{}).await.unwrap();
      assert!(!matches!(outcome,RunOutcome::Completed),"{kind}: {outcome:?}");
      assert_eq!(before, active_entries(&session));
      let events=read_all(session.reader().get_events());
      assert!(!events.iter().any(|event|matches!(event,SessionEvent::CompactionSummary{..})),"invalid summary committed: {kind}");
      assert!(events.iter().any(|event|match event {
        SessionEvent::CompactionSummaryFailed{outcome:RunOutcome::StreamFailed(partial)}=>kind=="output-limit"&&matches!(partial.reason,wish_core::protocol::model_use::stream::IncompleteReason::OutputLimit),
        SessionEvent::CompactionSummaryFailed{outcome:RunOutcome::Failed(Error::Malformed(message))}=>kind!="output-limit"&&message.contains("non-empty assistant text"),
        _=>false,
      }),"{kind}: {events:?}");
    }
  });
}

fn normal_runs_never_execute_speculative_summaries() {
  struct Model { main: AtomicUsize, summary: AtomicUsize }
  impl ModelCaller for Model {
    type Stream = Events;
    fn get_model_use_protocol(&self) -> Option<wish_core::protocol::model_use::ModelUseProtocol> {
      Some(wish_core::protocol::model_use::ModelUseProtocol::GoogleGenerateContent)
    }
    async fn call(&self, request: &Request) -> Result<CallResponse<Events>, Error> {
      if is_summary_request(request) {
        self.summary.fetch_add(1, Ordering::SeqCst);
        return Err(Error::Transport(wish_core::protocol::error::TransportFailure {
          retryable: false, message: "await headers: no receipt".into(),
        }));
      }
      let n = self.main.fetch_add(1, Ordering::SeqCst);
      Ok(text_response("turn", if n < 4 {StopReason::Continue} else {StopReason::Stop}, 20, 1))
    }
  }
  block_on(async {
    let model = Model { main: 0.into(), summary: 0.into() };
    let mut session = compact_session();
    let mut config = session.get_config().clone();
    config.compaction.as_mut().unwrap().segment_tokens = 1;
    session.set_config(config).unwrap();
    for _ in 0..2 {
      session.resume().unwrap();
      assert!(matches!(wish_core::executor::run(&model, &mut session, &Executor, &ExecutionControl::new(), |_| {}).await.unwrap(),RunOutcome::Completed));
      assert_eq!(model.summary.load(Ordering::SeqCst), 0);
    }
    assert_eq!(model.main.load(Ordering::SeqCst), 6);
  });
}
