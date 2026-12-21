use serde_json::{Value, json};
use wish_core::{
  executor::{ExecutionControl, tool::ToolExecutor},
  protocol::{ContentBlock, Message, Request},
  session::{
    EntryId, EntryOrigin, HistoryItem, Session, SessionConfig, ToolCall, ToolOutcome,
    history::query::*,
  },
  storage::{Storage, StorageOptions},
  tool::history::HistoryTools,
  utils::time::Timestamp,
};
fn user(text: &str) -> Message {
  Message::User { metadata: Value::Null, content: vec![ContentBlock::Text { text: text.into() }] }
}
fn seed() -> Session {
  let mut messages = vec![
    Message::System {
      metadata: Value::Null,
      content: vec![ContentBlock::Text { text: "fixed instructions".into() }],
    },
    Message::Developer {
      metadata: Value::Null,
      fixed: Some(true),
      content: vec![ContentBlock::Text { text: "developer guidance".into() }],
    },
    user("alpha needle 中文历史回顾 /workspace/src/main.rs"),
    Message::Assistant {
      phase: None,
      metadata: Value::Null,
      content: vec![ContentBlock::Text { text: "beta needle decision".into() }],
    },
    Message::Reasoning {
      source_model: None,
      metadata: Value::Null,
      plaintext: "reason needle".into(),
      display: Some("display".into()),
      signature: "signature_secret".into(),
      ciphertext: String::new(),
      replay_item: None,
      opaque_kind: None,
    },
    Message::ToolUse {
      metadata: Value::Null,
      call_id: "c1".into(),
      name: "shell".into(),
      arguments: json!({"command":"echo gamma"}),
    },
    Message::ToolResult {
      metadata: Value::Null,
      call_id: "c1".into(),
      name: "shell".into(),
      content: json!({"text":"gamma result"}),
    },
    Message::UpstreamCompaction {
      metadata: Value::Null,
      id: None,
      encrypted_content: "ciphertext_secret".into(),
    },
  ];
  messages[2].set_metadata(json!({"project":"wish","nullable":null,"flag":true}));
  messages[3].set_metadata(json!({"project":"other","flag":1}));
  let mut config = SessionConfig::new("test");
  config.stream = false;
  let mut session = Session::new(config).unwrap();
  session
    .import_history(messages.into_iter().map(|message| (message, EntryOrigin::Imported)).collect())
    .unwrap();
  session
}
/// Stores `message` as a context-only entry at the end of the active context, as importing a
/// summary does, and returns its ID.
fn context_entry(session: &mut Session, message: Message) -> EntryId {
  session.import_history(vec![(message, EntryOrigin::Context)]).unwrap();
  EntryId(session.reader().get_entries().len().unwrap() as usize - 1)
}
fn main() {
  let case = std::env::args().nth(1).unwrap();
  match case.as_str() {
    "filters" => filters(),
    "pages" => pages(),
    "tool" => tool(),
    "replies" => replies(),
    "write" | "read" => persist(&case),
    _ => panic!("unknown case"),
  }
}
fn filters() {
  let session = seed();
  let reader = session.reader().clone();
  for kind in [
    MessageType::System,
    MessageType::Developer,
    MessageType::User,
    MessageType::Assistant,
    MessageType::Reasoning,
    MessageType::ToolUse,
    MessageType::ToolResult,
    MessageType::UpstreamCompaction,
  ] {
    let page = reader
      .query_history(
        HistoryFilter { message_types: vec![kind], ..Default::default() },
        Default::default(),
      )
      .unwrap();
    assert_eq!(page.items.len(), 1, "{kind:?}");
    let time = page.items[0].record.recorded_at;
    assert_eq!(
      reader
        .query_history(
          HistoryFilter {
            message_types: vec![kind],
            since: Some(time),
            until: Some(Timestamp(time.0 + 1)),
            ..Default::default()
          },
          Default::default()
        )
        .unwrap()
        .items
        .len(),
      1
    );
    assert!(
      reader
        .query_history(
          HistoryFilter { message_types: vec![kind], until: Some(time), ..Default::default() },
          Default::default()
        )
        .unwrap()
        .items
        .is_empty()
    );
  }
  let tools = reader
    .query_history(
      HistoryFilter {
        kind: Some(HistoryKind::Message),
        tool_name: Some("shell".into()),
        ..Default::default()
      },
      Default::default(),
    )
    .unwrap();
  assert_eq!(tools.items.len(), 2);
  for (path, value, count) in [
    ("$.project", json!("wish"), 1),
    ("$.nullable", Value::Null, 1),
    ("$.missing", Value::Null, 0),
    ("$.flag", json!(true), 1),
    ("$.flag", json!(1), 1),
  ] {
    assert_eq!(
      reader
        .query_history(
          HistoryFilter {
            metadata: vec![MetadataFilter::Equals { path: path.into(), value }],
            ..Default::default()
          },
          Default::default()
        )
        .unwrap()
        .items
        .len(),
      count
    );
  }
  let created = reader
    .query_history(
      HistoryFilter {
        kind: Some(HistoryKind::Event),
        event_types: vec!["Created".into()],
        ..Default::default()
      },
      Default::default(),
    )
    .unwrap();
  assert_eq!(created.items.len(), 1);
  assert!(matches!(
    reader.read_history_item(created.items[0].record.sequence).unwrap().unwrap().content,
    HistoryContent::Event(_)
  ));
}
fn pages() {
  let mut session = seed();
  let reader = session.reader().clone();
  let filter = HistoryFilter { kind: Some(HistoryKind::Message), ..Default::default() };
  for order in [HistoryOrder::OldestFirst, HistoryOrder::NewestFirst] {
    let mut page = reader
      .query_history(filter.clone(), HistoryPageRequest { limit: 2, order, cursor: None })
      .unwrap();
    let mut found = vec![];
    let end = page.end_sequence;
    while let Some(cursor) = page.next.clone() {
      found.extend(page.items.iter().map(|hit| hit.record.sequence));
      // Appended events must not change the snapshot or displace matches on later pages.
      session.set_metadata(json!({"new":found.len()})).unwrap();
      page = reader
        .query_history(filter.clone(), HistoryPageRequest { limit: 2, order, cursor: Some(cursor) })
        .unwrap();
      assert_eq!(page.end_sequence, end);
    }
    found.extend(page.items.iter().map(|hit| hit.record.sequence));
    assert_eq!(found.len(), 8);
    assert!(found.windows(2).all(|pair| if order == HistoryOrder::OldestFirst {
      pair[0] < pair[1]
    } else {
      pair[0] > pair[1]
    }));
  }
  assert_eq!(reader.read_history_around(0, 10, 1).unwrap().len(), 2);
  assert!(reader.read_history_around(u64::MAX, 0, 0).unwrap().is_empty());
  assert!(
    reader.query_history(filter, HistoryPageRequest { limit: 0, ..Default::default() }).is_err()
  );
}
fn tool() {
  tokio::runtime::Builder::new_current_thread().enable_all().build().unwrap().block_on(async {
    let mut session=seed();let tool=HistoryTools::new(&session);
    let specs=tool.get_specifications();
    assert_eq!(specs.len(), 2);
    assert_eq!(specs[0].name, "history_read");
    assert_eq!(specs[1].name, "history_query");
    let replacement=context_entry(&mut session,user("shortened"));
    session.prepare_standby_generation([replacement]).unwrap();session.activate_standby_generation().unwrap();
    let control=ExecutionControl::new();
    let result=tool.execute(&ToolCall{call_id:"query".into(),name:"history_query".into(),arguments:json!({"filter":{"message_types":["user"]}})},&control).await;
    let ToolOutcome::Success(result)=result else{panic!("{result:?}")};
    assert_eq!(result["columns"],json!(["seq","gen","at","type","preview"]));
    assert_eq!(result["items"].as_array().unwrap().len(),1);
    let sequence=result["items"][0][0].as_u64().unwrap();
    let read=tool.execute(&ToolCall{call_id:"read".into(),name:"history_read".into(),arguments:json!({"sequence":sequence})},&control).await;
    let ToolOutcome::Success(read)=read else{panic!("{read:?}")};
    assert_eq!(read["anchor_seq"],sequence);
    assert!(read.to_string().contains("alpha needle"));
    for arguments in [json!({"page":{"limit":1}}),json!({"page":{"limit":1},"limit":2})] {
      let outcome=tool.execute(&ToolCall{call_id:"legacy".into(),name:"history_query".into(),arguments},&control).await;
      assert!(matches!(outcome,ToolOutcome::Failed(_)),"{outcome:?}");
    }
    let page = |cursor: Value| ToolCall{call_id:"flat".into(),name:"history_query".into(),arguments:json!({"limit":1,"filter":{},"cursor":cursor})};
    let first=tool.execute(&page(Value::Null),&control).await;
    let ToolOutcome::Success(output)=first else{panic!("{first:?}")};
    assert!(!output["next"].is_null());
    let second=tool.execute(&page(output["next"].clone()),&control).await;
    let ToolOutcome::Success(next)=second else{panic!("{second:?}")};
    assert_eq!(output["end_seq"],next["end_seq"]);
    assert_ne!(output["items"][0][0], next["items"][0][0]);
    let foreign=tool.execute(&ToolCall{call_id:"foreign".into(),name:"history_query".into(),arguments:json!({"session_id":"other"})},&control).await;
    assert!(matches!(foreign,ToolOutcome::Failed(_)));
    let mut config=session.get_config().clone();
    config.tools.extend(tool.get_specifications());
    session.set_config(config).unwrap();
    session.resume().unwrap();
    let result=wish_core::executor::run(&RecallModel,&mut session,&tool,&ExecutionControl::new(),|_|{}).await.unwrap();
    assert!(matches!(result,wish_core::session::RunOutcome::Completed));
    control.cancel();
    let cancelled=tool.execute(&ToolCall{call_id:"cancel".into(),name:"history_query".into(),arguments:json!({})},&control).await;
    assert!(matches!(cancelled,ToolOutcome::Cancelled));
  });
}
fn persist(mode: &str) {
  let path = std::env::args().nth(2).unwrap();
  let storage = Storage::open(path, StorageOptions::default()).unwrap();
  if mode == "write" {
    let mut session = Session::create(storage.clone(), "a", SessionConfig::new("test")).unwrap();
    // Import through the public queue/run interface so all persisted facts have normal history.
    let sender = session.create_sender();
    let mut first = user("alpha durable needle");
    first.set_metadata(json!({"keep": true}));
    sender.enqueue_message(first).unwrap();
    sender.enqueue_message(user("excluded corrupted payload")).unwrap();
    session.collect_inputs().unwrap();
    run_empty(&mut session);
    let mut other = Session::create(storage, "b", SessionConfig::new("test")).unwrap();
    other.create_sender().enqueue_message(user("alpha other-session secret")).unwrap();
    run_empty(&mut other);
  } else {
    // A reader of its own, in a process where nothing else owns the session.
    let reader = Session::load(storage, "a").unwrap().reader().clone();
    let result = reader.query_history(
      HistoryFilter {
        message_types: vec![MessageType::User],
        metadata: vec![MetadataFilter::Exists { path: "$.keep".into() }],
        ..Default::default()
      },
      Default::default(),
    ).unwrap();
    assert_eq!(result.items.len(), 1);
    let item = reader.read_history_item(result.items[0].record.sequence).unwrap().unwrap();
    assert!(matches!(item.record.item, HistoryItem::Message(_)));
  }
}
struct EmptyModel;
struct NoStream;
impl wish_core::executor::model::ModelStream for NoStream {
  async fn next(&mut self) -> Result<Option<wish_core::protocol::StreamEvent>, wish_core::Error> {
    Ok(None)
  }
}
impl wish_core::executor::model::ModelCaller for EmptyModel {
  type Stream = NoStream;
  async fn call(
    &self,
    _: &Request,
  ) -> Result<wish_core::executor::model::CallResponse<NoStream>, wish_core::Error> {
    Ok(wish_core::executor::model::CallResponse::Complete(Box::new(
      wish_core::protocol::Response {
        messages: vec![],
        stop_reason: wish_core::protocol::StopReason::Stop,
        usage: Default::default(),
        account_state: None,
      },
    )))
  }
}
struct NoTools;
impl ToolExecutor for NoTools {
  async fn execute(&self, _: &ToolCall, _: &ExecutionControl) -> ToolOutcome {
    panic!("unexpected tool")
  }
}
fn run_empty(session: &mut Session) {
  tokio::runtime::Builder::new_current_thread().enable_all().build().unwrap().block_on(async {
    wish_core::executor::run(&EmptyModel, session, &NoTools, &ExecutionControl::new(), |_| {})
      .await
      .unwrap();
  });
}

struct RecallModel;
impl wish_core::executor::model::ModelCaller for RecallModel {
  type Stream = NoStream;
  async fn call(
    &self,
    request: &Request,
  ) -> Result<wish_core::executor::model::CallResponse<NoStream>, wish_core::Error> {
    let recalled = request.conversation.iter().find_map(|message| match message {
      Message::ToolResult { call_id, content, .. } if call_id == "recall" => Some(content),
      _ => None,
    });
    let (messages, stop_reason) = if let Some(result) = recalled {
      assert_eq!(result["output"]["items"].as_array().unwrap().len(), 1);
      (vec![], wish_core::protocol::StopReason::Stop)
    } else {
      (
        vec![Message::ToolUse {
          metadata: Value::Null,
          call_id: "recall".into(),
          name: "history_query".into(),
          arguments: json!({"filter":{"message_types":["user"]}}),
        }],
        wish_core::protocol::StopReason::ToolUse,
      )
    };
    Ok(wish_core::executor::model::CallResponse::Complete(Box::new(
      wish_core::protocol::Response {
        messages,
        stop_reason,
        usage: Default::default(),
        account_state: None,
      },
    )))
  }
}

fn replies() {
  use std::sync::{Arc, Mutex};
  struct ScriptedModel(Arc<Mutex<Vec<wish_core::protocol::Response>>>);
  impl wish_core::executor::model::ModelCaller for ScriptedModel {
    type Stream = NoStream;
    async fn call(
      &self,
      _: &Request,
    ) -> Result<wish_core::executor::model::CallResponse<NoStream>, wish_core::Error> {
      let next = self.0.lock().unwrap().remove(0);
      Ok(wish_core::executor::model::CallResponse::Complete(Box::new(next)))
    }
  }
  struct EchoTool;
  impl ToolExecutor for EchoTool {
    async fn execute(&self, _: &ToolCall, _: &ExecutionControl) -> ToolOutcome {
      ToolOutcome::Success(json!({"ok": true}))
    }
  }
  let make_reply_user = |source: &str, text: &str| {
    let mut msg = user(text);
    msg.set_metadata(json!({
      "reference_sources": { (source): true },
      "references": [{"source": source, "text": "quoted"}]
    }));
    msg
  };
  let assistant_text = |text: &str| Message::Assistant {
    phase: None,
    metadata: Value::Null,
    content: vec![ContentBlock::Text { text: text.into() }],
  };
  let reasoning = |sig: &str| Message::Reasoning {
    source_model: None,
    metadata: Value::Null,
    plaintext: String::new(),
    display: None,
    signature: sig.into(),
    ciphertext: String::new(),
    replay_item: None,
    opaque_kind: None,
  };
  let resp = |messages: Vec<Message>, stop_reason: wish_core::protocol::StopReason| {
    wish_core::protocol::Response {
      messages,
      stop_reason,
      usage: Default::default(),
      account_state: None,
    }
  };

  tokio::runtime::Builder::new_current_thread().enable_all().build().unwrap().block_on(async {
    let mut config = SessionConfig::new("test");
    config.stream = false;
    let mut session = Session::new(config).unwrap();
    let sender = session.create_sender();
    let reader = session.reader().clone();

    // Case 1: Real answer followed by trailing thoughtSignature + empty Assistant text (Gemini pattern).
    sender.enqueue_message(make_reply_user("src_gemini", "ask gemini")).unwrap();
    let model = ScriptedModel(Arc::new(Mutex::new(vec![resp(
      vec![
        reasoning("sig-1"),
        assistant_text("real gemini answer"),
        reasoning("sig-2"),
        assistant_text(""),
      ],
      wish_core::protocol::StopReason::Stop,
    )])));
    wish_core::executor::run(&model, &mut session, &EchoTool, &ExecutionControl::new(), |_| {})
      .await
      .unwrap();
    let (links, _) = crate::reply_links::read(&reader,"src_gemini".into(), None).unwrap();
    assert_eq!(links.len(), 1);
    let item = reader.read_history_item(links[0]["reply"].as_u64().unwrap()).unwrap().unwrap();
    assert!(
      matches!(&item.content, HistoryContent::Message(entry)
        if matches!(&entry.message, Message::Assistant { content, .. }
          if matches!(&content[0], ContentBlock::Text { text } if text == "real gemini answer"))),
      "expected reply to resolve to non-empty assistant, got {item:?}"
    );

    // Case 2: Text answer, then ToolUse + ToolResult + Reasoning, ending with whitespace-only Assistant.
    sender.enqueue_message(make_reply_user("src_tool", "ask with tool")).unwrap();
    let model = ScriptedModel(Arc::new(Mutex::new(vec![
      resp(
        vec![
          assistant_text("answer before tool"),
          Message::ToolUse {
            metadata: Value::Null,
            call_id: "t1".into(),
            name: "echo".into(),
            arguments: json!({}),
          },
        ],
        wish_core::protocol::StopReason::ToolUse,
      ),
      resp(
        vec![reasoning("sig-after-tool"), assistant_text("   \n\t  ")],
        wish_core::protocol::StopReason::Stop,
      ),
    ])));
    wish_core::executor::run(&model, &mut session, &EchoTool, &ExecutionControl::new(), |_| {})
      .await
      .unwrap();
    let (links, _) = crate::reply_links::read(&reader,"src_tool".into(), None).unwrap();
    assert_eq!(links.len(), 1);
    let item = reader.read_history_item(links[0]["reply"].as_u64().unwrap()).unwrap().unwrap();
    assert!(
      matches!(&item.content, HistoryContent::Message(entry)
        if matches!(&entry.message, Message::Assistant { content, .. }
          if matches!(&content[0], ContentBlock::Text { text } if text == "answer before tool"))),
      "expected reply to backtrack across ToolUse/Reasoning to visible assistant, got {item:?}"
    );

    // Case 3: Image-only Assistant followed by empty text Assistant resolves to the image Assistant.
    sender.enqueue_message(make_reply_user("src_img", "ask image")).unwrap();
    let model = ScriptedModel(Arc::new(Mutex::new(vec![resp(
      vec![
        Message::Assistant {
          phase: None,
          metadata: Value::Null,
          content: vec![ContentBlock::ImageRef {
            mime_type: "image/png".into(),
            resource_id: "a".repeat(64),
            byte_count: 128,
            dimensions: None,
          }],
        },
        assistant_text(""),
      ],
      wish_core::protocol::StopReason::Stop,
    )])));
    wish_core::executor::run(&model, &mut session, &EchoTool, &ExecutionControl::new(), |_| {})
      .await
      .unwrap();
    let (links, _) = crate::reply_links::read(&reader,"src_img".into(), None).unwrap();
    assert_eq!(links.len(), 1);
    let item = reader.read_history_item(links[0]["reply"].as_u64().unwrap()).unwrap().unwrap();
    assert!(
      matches!(&item.content, HistoryContent::Message(entry)
        if matches!(&entry.message, Message::Assistant { content, .. }
          if matches!(&content[0], ContentBlock::ImageRef { .. }))),
      "expected image-only assistant to be treated as visible reply, got {item:?}"
    );

    // Case 4: Only empty/whitespace Assistant messages -> skipped, no unlocatable link.
    sender.enqueue_message(make_reply_user("src_empty", "ask empty")).unwrap();
    let model = ScriptedModel(Arc::new(Mutex::new(vec![resp(
      vec![assistant_text(""), assistant_text("   ")],
      wish_core::protocol::StopReason::Stop,
    )])));
    wish_core::executor::run(&model, &mut session, &EchoTool, &ExecutionControl::new(), |_| {})
      .await
      .unwrap();
    let (links, _) = crate::reply_links::read(&reader,"src_empty".into(), None).unwrap();
    assert!(links.is_empty(), "empty-only assistant turns should not produce reply links: {links:?}");
  });
}
