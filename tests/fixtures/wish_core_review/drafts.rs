// The byte-slice helper belongs to this fixture; production callers stream HTTP bodies.
async fn upload(app: &Arc<App>, id: String, body: &[u8]) -> Result<resources::Resource, ApplicationError> {
  upload_stream(app, id, futures_util::stream::once(async { Ok::<_, std::io::Error>(body) })).await
}
pub(super) async fn review_fixture(directory: std::path::PathBuf) {
  use serde_json::json;
  let config = serde_json::from_value(json!({
    "data_dir":directory.join("data"), "providers":{"mock":{
      "protocol":"openai_chat", "base_url":"http://127.0.0.1:1", "path":"/call", "auth":"none"
    }}
  }))
  .unwrap();
  std::fs::write(
    directory.join("config.json"),
    serde_json::to_vec(&config).unwrap(),
  )
  .unwrap();
  let app = App::open(&config, directory.join("config.json"))
    .await
    .unwrap();
  let id = uuid::Uuid::new_v4().to_string();
  let creation = app.creation_lock.lock().await;
  let resource = tokio::time::timeout(Duration::from_secs(2), upload(&app, id.clone(), b"draft"))
    .await
    .expect("upload must not acquire the session creation lock")
    .unwrap();
  assert_eq!(resource.byte_count, 5);
  drop(creation);
  let mut drafts = app.drafts.lock().await;
  assert!(drafts.loaded);
  assert_eq!(drafts.sizes.len(), 1);
  let bytes = drafts.sizes[&id];
  assert_eq!(bytes, 5, "quota counts the stored payload; metadata lives in SQLite");
  let create = json!({"provider":"mock","cwd":directory,"config":{"model":"fixture","stream":false,"tools":[],"run":{"tools":"Serial"}}, "tools":{"shell":false}});
  let mut adopting = create.clone();
  adopting["first_input"] = json!({"request_id":id,"text":"hello"});
  {
    let waiting = app.create_session(serde_json::from_value(adopting).unwrap());
    tokio::pin!(waiting);
    assert!(futures_util::poll!(&mut waiting).is_pending());
    let slot = tokio::time::timeout(
      Duration::from_secs(2),
      app.create_session(serde_json::from_value(create.clone()).unwrap()),
    )
    .await
    .expect("adoption waiting for draft reconciliation must not hold creation admission")
    .unwrap();
    assert!(slot.reader.get_history().len().unwrap() > 0);
  }
  let cached_id = app.sessions.active().await.keys().next().unwrap().clone();
  let slot = app.get_session(&cached_id).await.unwrap();
  app.sessions.reap(1000).await;
  assert!(
    app.sessions.active().await.contains_key(&cached_id),
    "a live slot reference pins the cache"
  );
  let history_len = slot.reader.get_history().len().unwrap();
  drop(slot);
  app.sessions.reap(1000).await;
  assert!(
    !app.sessions.active().await.contains_key(&cached_id),
    "unused stable sessions are evicted"
  );
  let reopened = app.get_session(&cached_id).await.unwrap();
  assert_eq!(
    reopened.reader.get_history().len().unwrap(),
    history_len,
    "unloading preserves history"
  );
  let tasks = reopened.tools.task_manager().await.unwrap().clone();
  drop(reopened);
  app.sessions.reap(1000).await;
  assert!(
    app.sessions.active().await.contains_key(&cached_id),
    "independent process supervision pins its session"
  );
  let control = crate::executor::ExecutionControl::new();
  let running = tasks
    .run(
      serde_json::from_value(json!({"operation":"start","command":"sleep 10","timeout":0}))
        .unwrap(),
      &control,
    )
    .await
    .unwrap();
  let execution_id = running["execution_id"].as_str().unwrap().to_owned();
  drop(tasks);
  app.sessions.reap(1000).await;
  assert!(
    app.sessions.active().await.contains_key(&cached_id),
    "a running process pins its session even without independent task manager owners"
  );
  let slot = app.get_session(&cached_id).await.unwrap();
  let tasks = slot.tools.tasks().unwrap().clone();
  tasks
    .run(
      serde_json::from_value(
        json!({"operation":"kill","execution_id":execution_id,"mode":"force"}),
      )
      .unwrap(),
      &control,
    )
    .await
    .unwrap();
  tasks.wait_for_completion(&execution_id).await.unwrap();
  drop(slot);
  drop(tasks);
  app.sessions.reap(1000).await;
  assert!(
    !app.sessions.active().await.contains_key(&cached_id),
    "idle process managers can be unloaded after external owners release them"
  );
  let mut cache_ids = Vec::new();
  for _ in 0..33 {
    let slot = app
      .create_session(serde_json::from_value(create.clone()).unwrap())
      .await
      .unwrap();
    cache_ids.push(slot.get_descriptor().id);
  }
  let recent = app.get_session(&cache_ids[0]).await.unwrap();
  recent
    .last_access
    .store(100, std::sync::atomic::Ordering::Relaxed);
  drop(recent);
  app.sessions.reap(100).await;
  assert_eq!(
    app.sessions.active().await.len(),
    32,
    "LRU bounds inactive slots before their TTL expires"
  );
  assert!(
    app.sessions.active().await.contains_key(&cache_ids[0]),
    "most recently accessed entry survives LRU pressure"
  );
  drop(drafts);
  upload(&app, id.clone(), b"draft").await.unwrap();
  let mut drafts = app.drafts.lock().await;
  assert_eq!(drafts.sizes.len(), 1);
  assert_eq!(
    drafts.sizes[&id], bytes,
    "idempotent uploads do not grow the cached total"
  );
  drafts.adopted(&id);
  assert!(drafts.sizes.is_empty());
  drafts.sizes.insert(id, MAX_BYTES);
  drop(drafts);
  assert!(
    upload(&app, uuid::Uuid::new_v4().to_string(), b"x")
      .await
      .is_err(),
    "cached quota remains enforced"
  );
  // A slow stream reserves quota without pinning the global draft/creation lock.
  app.drafts.lock().await.loaded = false;
  let slow_id = uuid::Uuid::new_v4().to_string();
  let (release, wait) = tokio::sync::oneshot::channel::<()>();
  let task_app = app.clone();
  let task_id = slow_id.clone();
  let slow = tokio::spawn(async move {
    upload_stream(&task_app, task_id, futures_util::stream::once(async move {
      let _ = wait.await;
      Ok::<_, std::io::Error>(b"slow upload".to_vec())
    })).await
  });
  tokio::time::timeout(Duration::from_secs(2), async {
    loop {
      if app.drafts.lock().await.reservations.contains_key(&slow_id) { break; }
      tokio::task::yield_now().await;
    }
  }).await.unwrap();
  let independent_id = uuid::Uuid::new_v4().to_string();
  tokio::time::timeout(Duration::from_secs(2), upload(&app, independent_id.clone(), b"independent"))
    .await.expect("a slow upload must not block another draft").unwrap();
  let mut independent = create.clone();
  independent["first_input"] = json!({"request_id":independent_id,"text":"hello"});
  tokio::time::timeout(Duration::from_secs(2), app.create_session(serde_json::from_value(independent).unwrap()))
    .await.expect("a slow upload must not block unrelated first-input creation").unwrap();
  assert!(tokio::time::timeout(Duration::from_millis(30), lock_owner(&app, &slow_id)).await.is_err(),
    "adoption of the same draft waits for publication");
  slow.abort();
  let _ = slow.await;
  drop(release);
  tokio::time::timeout(Duration::from_secs(2), upload(&app, slow_id, b"retry after cancellation"))
    .await.expect("cancellation releases ownership and quota").unwrap();
  // Failed first input must release the quota for the removed draft immediately.
  let failed_id = uuid::Uuid::new_v4().to_string();
  upload(&app, failed_id.clone(), b"not an image").await.unwrap();
  let mut invalid = create.clone();
  invalid["first_input"] = json!({"request_id":failed_id,"text":"image", "attachments":[{
    "kind":"image", "id":resources::resource_id(b"not an image")
  }]});
  assert!(app.create_session(serde_json::from_value(invalid).unwrap()).await.is_err());
  assert!(!app.data_dir.resources(&failed_id).exists());
  assert!(!app.drafts.lock().await.sizes.contains_key(&failed_id));

  let recipient = app.create_session(serde_json::from_value(create.clone()).unwrap()).await.unwrap();
  let recipient_id = recipient.get_descriptor().id;
  // Accepted-UUID retries follow normal upload publication, aliases and visible membership.
  let writer = recipient.resource_publication.clone().write_owned().await;
  let retry = upload(&app, recipient_id.clone(), b"accepted upload");
  tokio::pin!(retry);
  assert!(tokio::time::timeout(Duration::from_millis(30), &mut retry).await.is_err());
  assert!(!app.data_dir.resources(&recipient_id).join(resources::resource_id(b"accepted upload")).exists());
  drop(writer);
  let uploaded = retry.await.unwrap();
  let page = resources::catalog::list(&app.management, &recipient_id, &app.data_dir.resources(&recipient_id), 0, 100, false).unwrap();
  assert!(page.items.iter().any(|item| item.id == uploaded.id && item.visible));
  assert!(recipient.aliases.snapshot().values().any(|id| id == &uploaded.id));

  use base64::Engine;
  let mut image = std::io::Cursor::new(Vec::new());
  image::DynamicImage::new_rgb8(3, 2).write_to(&mut image, image::ImageFormat::Png).unwrap();
  let image_bytes = image.into_inner();
  let image_id = resources::resource_id(&image_bytes);
  let message = crate::protocol::Message::User { metadata: json!(null), content: vec![
    crate::protocol::ContentBlock::Image { mime_type: "image/png".into(), data_base64:
      base64::engine::general_purpose::STANDARD.encode(image_bytes) }
  ]};
  let writer = recipient.resource_publication.clone().write_owned().await;
  let enqueue = recipient.enqueue(message);
  tokio::pin!(enqueue);
  assert!(tokio::time::timeout(Duration::from_millis(30), &mut enqueue).await.is_err());
  assert!(!app.data_dir.resources(&recipient_id).join(&image_id).exists());
  drop(writer);
  enqueue.await.unwrap();
  let retained = recipient.lock_idle_or_conflict().await.unwrap()
    .resource_dependencies(super::library_cleanup::references(recipient.aliases.snapshot())).unwrap();
  assert!(retained.contains(&image_id), "publication ends only after the queue owns the image");

  let writer = recipient.resource_publication.clone().write_owned().await;
  let link = super::library_items::link_path(&app, &recipient_id, super::library_items::LinkPath {
    path: directory.join("missing-link-target").to_string_lossy().into_owned(),
    parent: None,
  });
  tokio::pin!(link);
  assert!(tokio::time::timeout(Duration::from_millis(30), &mut link).await.is_err());
  drop(writer);
  let error = link.await.err().expect("a nonexistent Library link must fail after waiting for publication");
  assert_eq!(error.kind.http_status(), 404);

  let sender = app.create_session(serde_json::from_value(create).unwrap()).await.unwrap();
  let sender_id = sender.get_descriptor().id;
  let source = super::attachments::upload_stream(&app, &sender_id,
    futures_util::stream::once(async { Ok::<_, std::io::Error>(b"shared resource") }), false, None).await.unwrap();
  let writer = recipient.resource_publication.clone().write_owned().await;
  let send = super::peer_commands::send_inner(app.clone(), (sender_id, recipient_id.clone()), sender,
    serde_json::from_value(json!({"text":source.id})).unwrap());
  tokio::pin!(send);
  assert!(tokio::time::timeout(Duration::from_millis(30), &mut send).await.is_err());
  assert!(!app.data_dir.resources(&recipient_id).join(&source.id).exists());
  drop(writer);
  tokio::time::timeout(Duration::from_secs(2), send).await.unwrap().unwrap();
  assert!(app.data_dir.resources(&recipient_id).join(&source.id).exists());
  app.begin_shutdown().await;
  app.finish_shutdown().await.unwrap();
}
