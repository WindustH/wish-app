//! Coordinate the real supervisor and foreground handoff at the persistence lock.
//! This module is compiled only into the external fixture, never the product.
use super::*;

pub(crate) async fn run(root: &std::path::Path) {
  tokio::fs::create_dir_all(root).await.unwrap();
  let path = root.join("edited.txt");
  tokio::fs::write(&path, b"before\n").await.unwrap();
  let manager = TaskManager::new(TaskConfig::new(root, root.join("captures"))).await.unwrap();
  let runner = manager.clone();
  let foreground = tokio::spawn(async move {
    runner.foreground_responsive(
      "while [ ! -f finish ]; do sleep .01; done; printf 'after\\n' > edited.txt; printf final-output; exit 7".into(),
      None, vec![path], true, &ExecutionControl::new(),
      Some(Box::pin(async { Ok(()) })),
    ).await.unwrap()
  });
  let execution = loop {
    if let Some(task) = manager.lock_registry().unwrap().executions.values().next().cloned() {
      break task;
    }
    tokio::time::sleep(Duration::from_millis(5)).await;
  };
  // Let the initial record finish, then queue the exit commit before the input
  // grace expires. Tokio's FIFO mutex orders exit before the delayed handoff.
  execution.persist().await.unwrap();
  let held = execution.record_lock.lock().await;
  tokio::fs::write(root.join("finish"), b"").await.unwrap();
  while tokio::fs::read(&execution.output_path).await.unwrap_or_default() != b"final-output" {
    tokio::time::sleep(Duration::from_millis(5)).await;
  }
  tokio::time::sleep(Duration::from_millis(1150)).await;
  drop(held);
  let result = foreground.await.unwrap();
  assert_eq!(result.output["return_reason"], "exited", "{:#?}", result.output);
  assert_eq!(result.output["process"]["exit_code"], 7);
  assert_eq!(result.output["text"], "final-output");
  assert_eq!(result.output["yielded_for_input"], false);
  assert_eq!(result.output["background"], false);
  assert!(result.failed);
  assert!(result.edits[0]["diff"].as_str().unwrap().contains("+after"));
  // Poll both contenders while the real persistence lock is held. This orders
  // them without scheduler timing: whichever reserves ownership first must win.
  for detach_first in [true, false] {
    let execution = manager.spawn("sleep 10".into(), None, false, Vec::new(), &ExecutionControl::new()).await.unwrap();
    execution.persist().await.unwrap();
    let held = execution.record_lock.lock().await;
    let mut detach = Box::pin(execution.try_background(None));
    let mut cancel = Box::pin(execution.interrupt_foreground(None));
    if detach_first {
      assert!(futures_util::poll!(&mut detach).is_pending());
      assert!(futures_util::poll!(&mut cancel).is_pending());
    } else {
      assert!(futures_util::poll!(&mut cancel).is_pending());
      assert!(futures_util::poll!(&mut detach).is_pending());
    }
    drop(held);
    let (detached, cancelled) = tokio::join!(detach, cancel);
    assert_eq!(detached.unwrap(), detach_first);
    assert_eq!(cancelled.unwrap(), !detach_first);
    assert_eq!(*execution.background.borrow(), detach_first);
    if detach_first { assert_eq!(execution.get_snapshot().status, Status::Running); }
    else { assert_ne!(execution.get_snapshot().status, Status::Running); }
    execution.terminate(KillMode::Force).await.unwrap();
  }
  manager.shutdown().await.unwrap();
}
