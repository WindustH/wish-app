pub(super) async fn run(root: std::path::PathBuf) {
  use crate::{protocol::{ContentBlock, Message}, storage::resources};
  use std::sync::Arc;
  use super::model_images::{InputKinds, InputProjection, MediaStore, project_inputs};
  let config: super::config::Config = serde_json::from_value(serde_json::json!({"providers":{"mock":{
    "protocol":"openai_chat","base_url":"http://127.0.0.1:1","path":"/call","auth":"none"
  }}})).unwrap();
  let provider = super::provider::Provider::configured("mock", &config.providers["mock"], &config, Default::default()).unwrap();
  let db = Arc::new(crate::storage::management::ManagementStore::open(&root.join("management.sqlite")).unwrap());
  let directory = root.join("source");
  // A decodable PNG with padding gives a precise wire-size boundary without a large fixture.
  use base64::Engine;
  let mut bytes = base64::engine::general_purpose::STANDARD.decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aN1sAAAAASUVORK5CYII="
  ).unwrap();
  bytes.resize(crate::utils::model_image::MAX_OUTPUT_BYTES, 0);
  let id = resources::resource_id(&bytes);
  resources::save_input_bytes(&db, "source", &directory, &bytes).unwrap();
  let store = MediaStore { management: db.clone(), owner: "source".into(), resource_dir: directory.clone() };
  let original: Vec<_> = (0..12).map(|index| Message::User {
    metadata: serde_json::json!({"index":index}),
    content: vec![ContentBlock::ImageRef { resource_id: id.clone(), mime_type: "image/png".into(), byte_count: bytes.len(), dimensions: None }],
  }).collect();
  let mut messages = original.clone();
  let (included, deliveries) = project_inputs(&provider, "fixture", &store, InputKinds::default(), &mut messages, InputProjection::CountTokens).await.unwrap();
  assert!(included.images);
  assert_eq!(deliveries.iter().filter(|delivery| delivery.reason == Some("image budget exceeded")).count(), 4);
  let mut total = 0;
  let mut images = 0;
  for (index, message) in messages.iter().enumerate() {
    let Message::User { content, .. } = message else { unreachable!() };
    assert!(!content.iter().any(|block| matches!(block, ContentBlock::Text { .. })), "pure projection must not invent history notices");
    for block in content {
      if let ContentBlock::Image { data_base64, .. } = block {
        assert!(index >= 4, "newest images win");
        total += data_base64.len(); images += 1;
      }
    }
    if index < 4 { assert!(content.is_empty()); }
  }
  assert_eq!(images, 8);
  assert!(total <= crate::utils::model_image::MAX_WIRE_BYTES);
  assert!(matches!(&original[0], Message::User { content, .. } if matches!(content[0], ContentBlock::ImageRef { .. })));
  let mut unsupported = original.clone();
  assert!(!project_inputs(&provider, "fixture", &store, InputKinds { images: true, ..Default::default() }, &mut unsupported, InputProjection::CountTokens).await.unwrap().0.images);
  assert!(!serde_json::to_string(&unsupported).unwrap().contains("data_base64"));
  assert!(resources::catalog::contains(&db, "source", &id).unwrap());
  // A single-item check does not open a corrupt unrelated Library or descriptor.
  std::fs::write(directory.join(".library.json"), "invalid").unwrap();
  std::fs::write(directory.join(format!("{}.json", "a".repeat(64))), "invalid").unwrap();
  assert!(resources::catalog::contains(&db, "source", &id).unwrap());
  assert!(!resources::catalog::contains(&db, "source", &"a".repeat(64)).unwrap());
  assert!(!resources::catalog::contains(&db, "source", "../../outside").unwrap());
  // Visibility persists across repeat imports and is scoped to the owner, not the hash.
  resources::library::record_upload(&db, "source", &id, Some("old.png".into()), false).unwrap();
  assert!(resources::library::item(&db, "source", &id).unwrap().0.visible);
  resources::library::update(&db, "source", &id, resources::library::Patch { visible: Some(false), ..Default::default() }).unwrap();
  resources::save_input_bytes(&db, "source", &directory, &bytes).unwrap();
  resources::save_input_bytes(&db, "other", &root.join("other"), &bytes).unwrap();
  resources::library::record_upload(&db, "other", &id, None, false).unwrap();
  assert!(resources::library::item(&db, "other", &id).unwrap().0.visible);
  assert!(!resources::library::item(&db, "source", &id).unwrap().0.visible);
  crate::session::review_reply_queries();
}

pub(super) async fn runtime(root: std::path::PathBuf) {
  use crate::{application::app::App, executor::model::ModelCaller, protocol::{ContentBlock, Message}, session::{SessionEvent, SessionPhase}};
  use serde_json::json;
  use std::time::{Duration, Instant};
  let config = serde_json::from_value(json!({"data_dir":root.join("data"),"providers":{"mock":{
    "protocol":"openai_chat","base_url":"http://127.0.0.1:1","path":"/call","auth":"none"
  }}})).unwrap();
  std::fs::write(root.join("config.json"), serde_json::to_vec(&config).unwrap()).unwrap();
  let app = App::open(&config, root.join("config.json")).await.unwrap();
  let slot = app.create_session(serde_json::from_value(json!({"provider":"mock","cwd":root,
    "config":{"model":"fixture","stream":false,"tools":[],"run":{"tools":"Serial"}},"tools":{"shell":false}
  })).unwrap()).await.unwrap();
  // An exclusive management writer must not stall the current-thread runtime's observer.
  let database = root.join("data/management.sqlite");
  let (started, ready) = std::sync::mpsc::channel();
  let (release, wait) = std::sync::mpsc::channel();
  let thread = std::thread::spawn(move || {
    let db = rusqlite::Connection::open(database).unwrap();
    db.execute_batch("BEGIN IMMEDIATE").unwrap();
    started.send(()).unwrap();
    let _ = wait.recv_timeout(Duration::from_secs(1));
    db.execute_batch("ROLLBACK").unwrap();
  });
  ready.recv().unwrap();
  let start = Instant::now();
  slot.observe(&SessionEvent::StateChanged { from: SessionPhase::Idle, to: SessionPhase::Idle });
  tokio::time::sleep(Duration::from_millis(10)).await;
  assert!(start.elapsed() < Duration::from_millis(500), "database persistence blocked the async worker");
  release.send(()).unwrap(); thread.join().unwrap();

  #[cfg(unix)] {
    // Probing structure must not open a stored image: this FIFO has no writer.
    use std::{ffi::CString, os::unix::ffi::OsStrExt};
    use base64::Engine;
    let bytes = base64::engine::general_purpose::STANDARD.decode(
      "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aN1sAAAAASUVORK5CYII="
    ).unwrap();
    let id = crate::storage::resources::resource_id(&bytes);
    let directory = root.join("data/resources").join(slot.get_descriptor().id);
    let path = directory.join(&id);
    let name = CString::new(path.as_os_str().as_bytes()).unwrap();
    assert_eq!(unsafe { libc::mkfifo(name.as_ptr(), 0o600) }, 0);
    let mut request = slot.session.lock().await.build_request().unwrap();
    request.conversation.push(Message::User { metadata: json!(null), content: vec![ContentBlock::ImageRef {
      resource_id: id, mime_type: "image/png".into(), byte_count: bytes.len(), dimensions: None,
    }] });
    let model = slot.make_model(app.get_provider("mock").unwrap());
    tokio::time::timeout(Duration::from_millis(500), model.validate_request(&request)).await.unwrap().unwrap();
    tokio::time::timeout(Duration::from_millis(500), model.inspect(&request)).await.unwrap().unwrap();
    std::fs::remove_file(path).unwrap();
  }
  // A handoff result can be observed after the process has already finished.
  // It still needs exactly one completion notice; no real model is scheduled.
  let tasks = slot.tools.task_manager().await.unwrap();
  let mut result = tasks.foreground("printf finished; exit 7".into(), None, vec![], false,
    &crate::executor::ExecutionControl::new()).await.unwrap().output;
  assert_eq!(result["process"]["status"], "exited");
  result["return_reason"] = "backgrounded".into();
  slot.tools.notify_background(&result, json!("printf finished; exit 7"), None).await;
  slot.tools.notify_background(&result, json!("printf finished; exit 7"), None).await;
  tokio::time::timeout(Duration::from_secs(2), async {
    loop {
      let events = slot.reader.get_events().read_page(0, 1000).unwrap();
      let count = events.items.iter().filter(|event| matches!(event.as_ref(),
        SessionEvent::Application(value) if value["type"] == "background_execution_finished")).count();
      if count > 0 { assert_eq!(count, 1); break; }
      tokio::time::sleep(Duration::from_millis(10)).await;
    }
  }).await.expect("completed handoff must deliver a notification");
  app.begin_shutdown().await;
  app.finish_shutdown().await.unwrap();
}
