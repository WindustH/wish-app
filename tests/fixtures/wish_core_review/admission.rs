//! Archive lifecycle invariants on the temporary application copy. No network or production hooks.
use super::{
  app::App, archives, browser::ClientConnection, error::ApplicationError, folder_access,
  session::SessionSlot, session_commands, task_access, terminal_access,
};
use serde_json::{Value, json};
use std::{
  path::PathBuf,
  sync::{Arc, Mutex, mpsc},
  time::Duration,
};
use tokio::sync::oneshot;

// Checkpoints are inserted only into the copied blocking operations.
struct Pause {
  entered: oneshot::Sender<()>,
  resume: mpsc::Receiver<bool>,
}
static PAUSE: Mutex<Option<Pause>> = Mutex::new(None);
pub(crate) fn checkpoint() -> Result<(), ApplicationError> {
  let pause = PAUSE.lock().unwrap().take();
  if let Some(pause) = pause {
    pause.entered.send(()).unwrap();
    if !pause.resume.recv_timeout(Duration::from_secs(8)).expect("archive was not resumed") {
      return Err(ApplicationError::internal("fixture writer failure"));
    }
  }
  Ok(())
}
fn pause() -> (oneshot::Receiver<()>, mpsc::Sender<bool>) {
  let (entered, ready) = oneshot::channel();
  let (resume, next) = mpsc::channel();
  assert!(PAUSE.lock().unwrap().replace(Pause { entered, resume: next }).is_none());
  (ready, resume)
}
async fn member(app: &Arc<App>, root: &std::path::Path, folder: Option<&str>) -> Arc<SessionSlot> {
  app
    .create_session(
      serde_json::from_value(json!({"provider":"mock", "cwd":root, "folder":folder,
        "config":{"model":"fixture","stream":false,"tools":[],"run":{"tools":"Serial"}},
        "tools":{"shell":true,"browser":true,"image_generate":true,"mcp":true}}))
      .unwrap(),
    )
    .await
    .unwrap()
}
async fn start(app: &Arc<App>, id: &str) -> Result<Value, ApplicationError> {
  task_access::as_user(
    app.clone(),
    id.into(),
    serde_json::from_value(json!({"action":"execute",
        "operation":{"operation":"start","command":"echo admitted","timeout":2}}))
    .unwrap(),
  )
  .await
}
fn refused<T>(result: Result<T, ApplicationError>) {
  let err = result.err().expect("archive admitted a new operation");
  assert_eq!((err.kind.http_status(), err.code(), err.message.as_str()),
    (409, "session.archiving", "session is being archived"));
}
async fn assert_sealed(app: &Arc<App>, member: &Arc<SessionSlot>) {
  let id = member.get_descriptor().id;
  let token = Some(member.bridge_token.as_str());
  refused(super::browser::execute(member, &json!({"action":"tabs","target":"server"}), None).await);
  refused(
    super::tool_commands::execute(
      app.clone(),
      id.clone(),
      token,
      crate::extensions::catalog::registrations()
        .iter()
        .find(|r| r.permission == crate::extensions::catalog::Permission::ImageGeneration)
        .unwrap()
        .name
        .into(),
      Some(json!({"prompt":"fixture"})),
    )
    .await,
  );
  refused(
    super::mcp_access::call(
      app.clone(),
      super::bridge_access::CommandSource::Shell { id: &id, token },
      serde_json::from_value(json!({"server":"none","tool":"none","arguments":{}})).unwrap(),
    )
    .await,
  );
  refused(start(app, &id).await);
  refused(ClientConnection::attach(member.clone()).await);
  refused(
    terminal_access::execute(
      app.clone(),
      id.clone(),
      crate::task::TerminalRequest::Start { cols: 80, rows: 24 },
    )
    .await,
  );
  refused(
    terminal_access::execute(
      app.clone(),
      id.clone(),
      crate::task::TerminalRequest::Write { id: "none".into(), data: "".into() },
    )
    .await,
  );
  refused(session_commands::run(app.clone(), id.clone()).await);
  refused(session_commands::compact(app.clone(), id.clone()).await);
  refused(
    session_commands::enqueue(
      app.clone(),
      id.clone(),
      serde_json::from_value(json!({"User": {"content":[]}})).unwrap(),
    )
    .await,
  );
  refused(
    session_commands::submit_input(
      app.clone(),
      id,
      serde_json::from_value(json!({"text":"fixture"})).unwrap(),
    )
    .await,
  );
}
async fn app(root: &std::path::Path) -> Arc<App> {
  let config = serde_json::from_value(json!({"data_dir":root.join("data"),"providers":{"mock":{
        "protocol":"openai_chat","base_url":"http://127.0.0.1:1","path":"/call","auth":"none"}}}))
  .unwrap();
  let path = root.join("config.json");
  std::fs::write(&path, serde_json::to_vec(&config).unwrap()).unwrap();
  App::open(&config, path).await.unwrap()
}

static DRAINED: Mutex<Option<oneshot::Sender<()>>> = Mutex::new(None);
pub(crate) fn drained() {
  if let Some(notify) = DRAINED.lock().unwrap().take() {
    notify.send(()).unwrap();
  }
}
// The crash switch exists only in this copied-source fixture subprocess.
static CRASH_AFTER_COMMIT: std::sync::atomic::AtomicBool =
  std::sync::atomic::AtomicBool::new(false);
pub(crate) fn after_tree_commit() {
  if CRASH_AFTER_COMMIT.load(std::sync::atomic::Ordering::Relaxed) {
    std::process::exit(73);
  }
}
pub(super) async fn tree(case: &str, root: PathBuf) {
  use super::session_edit::subtree;
  let database = root.join("data/management.sqlite");
  if case == "tree_recover" {
    let db = rusqlite::Connection::open(database).unwrap();
    let rows = |sql| db.query_row(sql, [], |r| r.get::<_, i64>(0)).unwrap();
    assert_eq!(rows("SELECT count(*) FROM sessions"), 1);
    assert_eq!(rows("SELECT count(*) FROM session_releases"), 2);
    assert_eq!(rows("SELECT count(*) FROM archives"), 0);
    let recorded: Vec<String> =
      serde_json::from_slice(&std::fs::read(root.join("members.json")).unwrap()).unwrap();
    let dirs = recorded.iter().map(|id| root.join("data/resources").join(id)).collect::<Vec<_>>();
    assert!(dirs.iter().all(|d| d.is_dir()));
    let app = app(&root).await;
    assert_eq!(rows("SELECT count(*) FROM session_releases"), 0);
    assert!(dirs.iter().all(|d| !d.exists()));
    app.begin_shutdown().await;
    app.finish_shutdown().await.unwrap();
    return;
  }
  let app = app(&root).await;
  let parent = member(&app, &root, None).await;
  let child = member(&app, &root, None).await;
  let outsider = member(&app, &root, None).await;
  let id = parent.get_descriptor().id;
  child.set_parent(Some(&id)).unwrap();
  let plan = subtree::preview(app.clone(), id.clone()).await.unwrap();
  let revision = plan["revision"].as_str().unwrap().to_owned();
  if case == "tree_crash" {
    std::fs::write(
      root.join("members.json"),
      serde_json::to_vec(&[&id, &child.get_descriptor().id]).unwrap(),
    )
    .unwrap();
    CRASH_AFTER_COMMIT.store(true, std::sync::atomic::Ordering::Relaxed);
    subtree::remove(app.clone(), id, revision).await.unwrap();
    panic!("expected a process exit after commit, before the first cleanup");
  }
  let (entered, resume) = pause();
  let release = tokio::spawn(subtree::remove(app.clone(), id.clone(), revision));
  entered.await.unwrap(); // All gates held; no removal committed or successful event yet.
  assert_sealed(&app, &parent).await;
  assert_sealed(&app, &child).await;
  outsider.set_parent(Some(&id)).unwrap(); // Late child: the final transaction must refuse.
  resume.send(true).unwrap();
  let e = release.await.unwrap().unwrap_err();
  assert_eq!(
    (e.kind.http_status(), e.message.as_str()),
    (409, "session subagents changed; review and try again")
  );
  assert_eq!(start(&app, &child.get_descriptor().id).await.unwrap()["process"]["exit_code"], 0);
  assert_eq!(subtree::preview(app.clone(), id).await.unwrap()["included_sessions"], 3);
  app.begin_shutdown().await;
  app.finish_shutdown().await.unwrap();
}
pub(super) async fn deletion(root: PathBuf) {
  let app = app(&root).await;
  let slot = member(&app, &root, None).await;
  let id = slot.get_descriptor().id;
  // Long independent readers (such as an outstanding MCP call) are not fake busy entries.
  // A queued writer rejects launches and socket input; on timeout it must release admission.
  let reader = slot.admit().unwrap();
  let remove = tokio::spawn(session_commands::delete_session(app.clone(), id.clone(), true));
  tokio::time::timeout(Duration::from_secs(2), async {
    while slot.check_admission().is_ok() {
      tokio::task::yield_now().await;
    }
  })
  .await
  .unwrap();
  refused(terminal_access::admit_socket_input(&app, &id, "unused").await);
  let before = app.lifecycle.tasks.len();
  slot.schedule(&app);
  assert_eq!(app.lifecycle.tasks.len(), before, "do not schedule a blocked turn");
  let err = remove.await.unwrap().unwrap_err();
  assert_eq!(
    (err.kind.http_status(), err.code(), err.message.as_str()),
    (409, "session.not_settled", "session did not settle; try again")
  );
  assert!(err.details.is_none());
  drop(reader);
  assert_eq!(start(&app, &id).await.unwrap()["process"]["exit_code"], 0);

  // Initial reader outlasts the force request. Poll a second async read behind the
  // queued writer: it must not enter even when the first reader releases its lease.
  let other = member(&app, &root, None).await;
  let old = other.admit().unwrap();
  let edit = other.update_lock.lock().await;
  let (signal, granted) = oneshot::channel();
  *DRAINED.lock().unwrap() = Some(signal);
  let deleting =
    tokio::spawn(session_commands::delete_session(app.clone(), other.get_descriptor().id, true));
  while other.check_admission().is_ok() {
    tokio::task::yield_now().await;
  }
  let reader = other.admission.clone().read_owned();
  tokio::pin!(reader);
  assert!(futures_util::poll!(&mut reader).is_pending());
  drop(old);
  granted.await.unwrap(); // delete now holds the writer; the edit lock keeps it there
  assert!(futures_util::poll!(&mut reader).is_pending());
  drop(edit);
  drop(reader.await);
  deleting.await.unwrap().unwrap();

  // Pause with final locks held before the durable decision. No new work, even from an
  // existing terminal connection; and a late child still wins atomically against deletion.
  let child = member(&app, &root, None).await;
  let (entered, resume) = pause();
  let remove = tokio::spawn(session_commands::delete_session(app.clone(), id.clone(), false));
  entered.await.unwrap();
  assert_sealed(&app, &slot).await;
  refused(terminal_access::admit_socket_input(&app, &id, "unused").await);
  child.set_parent(Some(&id)).unwrap();
  resume.send(true).unwrap();
  assert_eq!(
    remove.await.unwrap().unwrap_err().message,
    "session has subagents; archive the group instead"
  );
  assert_eq!(start(&app, &id).await.unwrap()["process"]["exit_code"], 0);
  app.begin_shutdown().await;
  app.finish_shutdown().await.unwrap();
}

pub(super) async fn run(root: PathBuf) {
  let app = app(&root).await;
  let outside = member(&app, &root, None).await;
  let outside_id = outside.get_descriptor().id;

  // Cancelling the caller cannot revoke a lease transferred to the blocking PTY worker.
  // Pause after the disposable PTY exists, but before handoff. Even a successful spawn
  // must never appear in the registry after its caller is cancelled.
  for complete in [true, false] {
    let (ready, resume) = pause();
    let pending = tokio::spawn(terminal_access::execute(
      app.clone(),
      outside_id.clone(),
      crate::task::TerminalRequest::Start { cols: 80, rows: 24 },
    ));
    ready.await.unwrap();
    pending.abort();
    assert!(pending.await.unwrap_err().is_cancelled());
    assert!(outside.admission.try_write().is_err());
    assert!(outside.resource_publication.try_write().is_err());
    resume.send(complete).unwrap();
    drop(outside.resource_publication.write().await);
    drop(outside.admission.write().await);
    let state = terminal_access::execute(
      app.clone(),
      outside_id.clone(),
      crate::task::TerminalRequest::State,
    )
    .await
    .unwrap();
    assert!(state["terminal"].is_null(), "an abandoned PTY was registered");
  }

  // These real file writers take the publication lock but must not be mistaken for an archive.
  for operation in ["delete", "library", "prune", "export"] {
    let (ready, resume) = pause();
    let (owner, id) = (app.clone(), outside_id.clone());
    let work = tokio::spawn(async move {
      match operation {
        "delete" => {
          let stream = futures_util::stream::once(async { Ok::<_, std::io::Error>(b"test file") });
          let file =
            super::attachments::upload_stream(&owner, &id, stream, false, None).await.unwrap();
          super::attachments::delete(&owner, &id, &file.id).await.unwrap();
        }
        "library" => {
          super::library_cleanup::cleanup(
            &owner,
            &id,
            serde_json::from_value(
              json!({"unused_hidden":true,"missing_links":false,"dry_run":true}),
            )
            .unwrap(),
          )
          .await
          .unwrap();
        }
        "prune" => {
          super::storage_cleanup::prune(
            owner,
            serde_json::from_value(json!({"sessions":[id],"dry_run":true})).unwrap(),
          )
          .await
          .unwrap();
        }
        _ => {
          archives::package(&owner, id, true, Default::default()).await.unwrap();
        }
      }
    });
    ready.await.unwrap();
    assert!(outside.resource_publication.try_read().is_err());
    outside.check_admission().unwrap();
    resume.send(true).unwrap();
    work.await.unwrap();
  }

  for kind in ["solo", "folder", "group"] {
    let folder = if kind == "folder" {
      Some(
        folder_access::create(
          app.clone(),
          serde_json::from_value(json!({"name":"Fixture"})).unwrap(),
        )
        .await
        .unwrap()["id"]
          .as_str()
          .unwrap()
          .to_owned(),
      )
    } else {
      None
    };
    let first = member(&app, &root, folder.as_deref()).await;
    let id = first.get_descriptor().id;
    let mut members = vec![first];
    if kind != "solo" {
      let second = member(&app, &root, folder.as_deref()).await;
      if kind == "group" {
        second.set_parent(Some(&id)).unwrap();
      }
      members.push(second);
    }
    // Force two different error exits. Group fails during the actual catalog transaction;
    // folder fails inside the writer. Both must release every member, not only the root.
    if kind == "group" {
      rusqlite::Connection::open(root.join("data/management.sqlite")).unwrap().execute_batch(
                "CREATE TRIGGER fixture_fail BEFORE INSERT ON archives BEGIN SELECT RAISE(ABORT,'fixture commit failure'); END;"
            ).unwrap();
    }
    let (ready, resume) = pause();
    let owner = app.clone();
    let archive = tokio::spawn(async move {
      if let Some(folder) = folder {
        archives::folder::release(owner, folder, None, true).await
      } else {
        archives::package(&owner, id, false, Default::default()).await
      }
    });
    ready.await.unwrap();
    for member in &members {
      assert_sealed(&app, member).await;
    }
    assert_eq!(start(&app, &outside_id).await.unwrap()["process"]["exit_code"], 0);
    resume.send(kind != "folder").unwrap();
    let result = archive.await.unwrap();
    if kind == "solo" {
      assert_eq!(result.unwrap()["kind"], "session");
      assert_eq!(
        start(&app, &members[0].get_descriptor().id).await.unwrap_err().kind.http_status(),
        404
      );
    } else {
      assert!(result.unwrap_err().to_string().contains(if kind == "group" {
        "fixture commit failure"
      } else {
        "fixture writer failure"
      }));
      for member in members {
        assert_eq!(
          start(&app, &member.get_descriptor().id).await.unwrap()["process"]["exit_code"],
          0
        );
      }
    }
  }
  app.begin_shutdown().await;
  app.finish_shutdown().await.unwrap();
}
