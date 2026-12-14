use serde_json::{Value, json};
use std::{
  path::{Path, PathBuf},
  time::Duration,
};
use wish_core::{
  executor::{ExecutionControl, tool::ToolExecutor},
  session::{ToolCall, ToolOutcome},
  task::TaskConfig, tool::shell::ShellTool,
};

async fn setup(root: &Path) -> ShellTool {
  tokio::fs::create_dir_all(root).await.unwrap();
  let mut config = TaskConfig::new(root, root.join("captures"));
  config.soft_timeout = Duration::from_millis(50);
  config.kill_grace = Duration::from_millis(30);
  config.stdin_write_timeout = Duration::from_millis(100);
  config.inline_bytes = 128;
  config.poll_bytes = 128;
  ShellTool::new(config).await.unwrap()
}
async fn call(shell: &ShellTool, arguments: Value, control: &ExecutionControl) -> Value {
  let name = match arguments.get("operation").and_then(Value::as_str) {
    Some("poll") => "shell_poll",
    Some("write") => "shell_write",
    Some("kill") => "shell_kill",
    _ => "shell_start",
  };
  match shell
    .execute(&ToolCall { call_id: "test".into(), name: name.into(), arguments }, control)
    .await
  {
    ToolOutcome::Success(value) | ToolOutcome::Report { output: value, failed: false, .. } => value,
    outcome => panic!("{outcome:?}"),
  }
}
async fn poll_until_done(shell: &ShellTool, id: &Value) -> Value {
  loop {
    let result = call(
      shell,
      json!({"operation":"poll", "execution_id":id, "max_bytes":100000,"wait_ms":30}),
      &ExecutionControl::new(),
    )
    .await;
    if result["process"]["status"] != "running" {
      return result;
    }
    tokio::time::sleep(Duration::from_millis(10)).await;
  }
}
async fn basic(root: &Path) {
  let shell = setup(root).await;
  let specs = shell.get_specifications();
  let names: Vec<_> = specs.iter().map(|spec| spec.name.as_str()).collect();
  assert_eq!(names, ["shell"]);
  assert!(specs[0].input_schema["properties"].get("edit").is_some());
  assert_eq!(specs[0].input_schema["required"], json!(["command"]));
  let control = ExecutionControl::new();
  let result =
    call(&shell, json!({"command":"printf out; printf err >&2; exit 7", "timeout":1}), &control)
      .await;
  // stdout/stderr are independent pipes; either read can complete first.
  assert!(matches!(result["text"].as_str(), Some("outerr" | "errout")));
  assert_eq!(result["process"]["exit_code"], 7);
  assert_eq!(result["return_reason"], "exited");
  assert_eq!(tokio::fs::read(result["output_path"].as_str().unwrap()).await.unwrap(), result["text"].as_str().unwrap().as_bytes());
  let result = call(&shell, json!({"command":"cat", "timeout":1}), &control).await;
  assert_eq!(result["process"]["exit_code"], 0); // Default stdin really is EOF.
  let result = call(&shell, json!({"command":"cat", "data":"hello", "timeout":1}), &control).await;
  assert_eq!(result["text"], "hello");
  assert_eq!(result["process"]["initial_input_bytes"], 5);
  let result = call(
    &shell,
    json!({"command":"printf written > proof.txt; cat proof.txt", "timeout":1}),
    &control,
  )
  .await;
  assert_eq!(result["text"], "written");
  assert_eq!(tokio::fs::read(root.join("proof.txt")).await.unwrap(), b"written");
  let outcome = shell
    .execute(
      &ToolCall {
        call_id: "bad".into(),
        name: "shell_start".into(),
        arguments: json!({"command":"touch invalid", "data":"%", "encoding":"base64"}),
      },
      &control,
    )
    .await;
  assert!(matches!(outcome, ToolOutcome::Failed(_)));
  assert!(!root.join("invalid").exists());
  shell.tasks().shutdown().await.unwrap();
}
async fn background(root: &Path) {
  let shell = setup(root).await;
  let control = ExecutionControl::new();
  let result =
    call(&shell, json!({"command":"sleep 0.1; printf finished", "timeout":0}), &control).await;
  assert_eq!(result["return_reason"], "soft_timeout");
  let done = poll_until_done(&shell, &result["execution_id"]).await;
  assert_eq!(done["text"], "finished");
  let result = call(
    &shell,
    json!({"command":"cat", "data":"first", "interactive":true, "timeout":0}),
    &control,
  )
  .await;
  let written = call(&shell, json!({"operation":"write", "execution_id":result["execution_id"], "data":"c2Vjb25kAA==", "encoding":"base64", "close":true}), &control).await;
  assert_eq!(written["write"]["accepted_bytes"], 7);
  let done = poll_until_done(&shell, &result["execution_id"]).await;
  assert_eq!(done["text"], "firstsecond\0"); // Initial and later writes cannot reorder.
  let bytes = call(&shell, json!({"operation":"poll", "execution_id":result["execution_id"], "offset":5,"encoding":"base64"}), &control).await;
  assert_eq!(bytes["text"], "c2Vjb25kAA==");
  assert_eq!(bytes["next_offset"], 12);
  shell.tasks().shutdown().await.unwrap();
}
async fn large_output(root: &Path) {
  let shell = setup(root).await;
  let result = call(
    &shell,
    json!({"command":"head -c 10000 /dev/zero; sleep 0.1; printf tail", "timeout":1}),
    &ExecutionControl::new(),
  )
  .await;
  assert_eq!(result["next_offset"], 128);
  assert!(result["return_reason"].as_str().unwrap().starts_with("output_"));
  let done = poll_until_done(&shell, &result["execution_id"]).await;
  assert_eq!(done["output_bytes"], 10004);
  let tail = call(&shell, json!({"operation":"poll", "execution_id":result["execution_id"], "offset":10000,"max_bytes":2}), &ExecutionControl::new()).await;
  assert_eq!(tail["text"], "ta");
  assert_eq!(tail["next_offset"], 10002);
  assert_eq!(tail["eof"], false);
  shell.tasks().shutdown().await.unwrap();
}
async fn interrupt(root: &Path) {
  let shell = setup(root).await;
  let control = ExecutionControl::new();
  let cancel = control.clone();
  let task = tokio::spawn(async move {
    tokio::time::sleep(Duration::from_millis(40)).await;
    cancel.cancel();
  });
  let result = call(&shell, json!({"command":"printf before; (trap '' TERM; sleep 0.3; printf leaked > leaked.txt) & wait", "timeout":5}), &control).await;
  task.await.unwrap();
  assert_eq!(result["return_reason"], "interrupted");
  assert_eq!(result["process"]["status"], "killed");
  assert_eq!(result["text"], "before");
  tokio::time::sleep(Duration::from_millis(350)).await;
  assert!(!root.join("leaked.txt").exists());
  let result =
    call(&shell, json!({"command":"sleep 5", "timeout":0}), &ExecutionControl::new()).await;
  let poll_control = ExecutionControl::new();
  poll_control.cancel();
  let outcome = shell.execute(&ToolCall { call_id:"poll".into(), name:"shell_poll".into(), arguments:json!({"execution_id":result["execution_id"], "wait_ms":1000}) }, &poll_control).await;
  assert!(matches!(outcome, ToolOutcome::Cancelled));
  let result2 = call(
    &shell,
    json!({"operation":"poll", "execution_id":result["execution_id"]}),
    &ExecutionControl::new(),
  )
  .await;
  assert_eq!(result2["process"]["status"], "running");
  let killed = call(
    &shell,
    json!({"operation":"kill", "execution_id":result["execution_id"],"mode":"force"}),
    &ExecutionControl::new(),
  )
  .await;
  assert_eq!(killed["process"]["status"], "killed");
  shell.tasks().shutdown().await.unwrap();
}
async fn shutdown(root: &Path) {
  let shell = setup(root).await;
  let result =
    call(&shell, json!({"command":"sleep 5", "timeout":0}), &ExecutionControl::new()).await;
  shell.tasks().shutdown().await.unwrap();
  let done = poll_until_done(&shell, &result["execution_id"]).await;
  assert_eq!(done["process"]["status"], "killed");
  let outcome = shell
    .execute(
      &ToolCall {
        call_id: "start".into(),
        name: "shell_start".into(),
        arguments: json!({"command":"touch after_shutdown"}),
      },
      &ExecutionControl::new(),
    )
    .await;
  assert!(matches!(outcome, ToolOutcome::Failed(_)));
  assert!(!root.join("after_shutdown").exists());
  // No reader on stdin: a bounded write returns partial byte count, then shutdown can still kill.
  let shell = setup(&root.join("stdin")).await;
  let result = call(
    &shell,
    json!({"command":"sleep 5", "interactive":true,"timeout":0}),
    &ExecutionControl::new(),
  )
  .await;
  let written = call(&shell, json!({"operation":"write", "execution_id":result["execution_id"],"data":"a".repeat(1024*1024)}), &ExecutionControl::new()).await;
  assert_eq!(written["write"]["timed_out"], true);
  assert!(written["write"]["accepted_bytes"].as_u64().unwrap() < 1024 * 1024);
  shell.tasks().shutdown().await.unwrap();
}
fn main() {
  let mut args = std::env::args().skip(1);
  let case = args.next().unwrap();
  if case == "helper" {
    let mode = args.next().unwrap();
    match mode.as_str() {
      "stdin" => {
        use std::io::{Read, Write};
        let mut bytes = Vec::new();
        std::io::stdin().read_to_end(&mut bytes).unwrap();
        std::io::stdout().write_all(&bytes).unwrap();
      }
      "delayed_file" => {
        let path = args.next().unwrap();
        std::thread::sleep(Duration::from_millis(500));
        std::fs::write(path, b"leaked").unwrap();
        println!("finished");
      }
      "tree" => {
        let path = args.next().unwrap();
        let _child = std::process::Command::new(std::env::current_exe().unwrap())
          .args(["helper", "delayed_file", &path])
          .spawn()
          .unwrap();
        println!("ready");
        std::thread::sleep(Duration::from_secs(10));
      }
      _ => panic!("unknown helper"),
    }
    return;
  }
  let root = PathBuf::from(args.next().unwrap());
  tokio::runtime::Builder::new_current_thread().enable_all().build().unwrap().block_on(async {
    match case.as_str() {
      "basic" => basic(&root).await,
      "tasks" => task_lifecycle(&root).await,
      "handoff" => wish_core::task::review_handoff(&root).await,
      "edit" => edit_files(&root).await,
      "background" => background(&root).await,
      "large_output" => large_output(&root).await,
      "interrupt" => interrupt(&root).await,
      "shutdown" => shutdown(&root).await,
      "executor" => executor_integration(&root).await,
      "windows" => windows_operations(&root).await,
      _ => panic!("unknown case"),
    }
  });
}

struct EmptyStream;
impl wish_core::executor::model::ModelStream for EmptyStream {
  async fn next(&mut self) -> Result<Option<wish_core::protocol::StreamEvent>, wish_core::Error> {
    Ok(None)
  }
}
struct ShellModel {
  calls: std::sync::atomic::AtomicUsize,
  command: String,
}
impl wish_core::executor::model::ModelCaller for ShellModel {
  type Stream = EmptyStream;
  async fn call(
    &self,
    request: &wish_core::protocol::Request,
  ) -> Result<wish_core::executor::model::CallResponse<EmptyStream>, wish_core::Error> {
    use wish_core::protocol::{ContentBlock, Message, Response, StopReason, Usage};
    let turn = self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
    let (messages, stop_reason) = if turn == 0 {
      (
        vec![Message::ToolUse {
          metadata: Value::Null,
          call_id: "shell-call".into(),
          name: "shell".into(),
          arguments: json!({"command":self.command,"timeout":5}),
        }],
        StopReason::ToolUse,
      )
    } else {
      assert!(
        request
          .conversation
          .iter()
          .any(|message| matches!(message, Message::ToolResult { content, .. }
        if content["output"]["text"] == "integrated"))
      );
      (
        vec![Message::Assistant {
          phase: None,
          metadata: Value::Null,
          content: vec![ContentBlock::Text { text: "done".into() }],
        }],
        StopReason::Stop,
      )
    };
    Ok(wish_core::executor::model::CallResponse::Complete(Box::new(Response {
      messages,
      stop_reason,
      usage: Usage::default(),
      account_state: None,
    })))
  }
}
async fn executor_integration(root: &Path) {
  use wish_core::session::{RunOutcome, Session, SessionConfig};
  let shell = setup(root).await;
  let mut config = SessionConfig::new("test");
  config.stream = false;
  config.tools.extend(shell.get_specifications());
  let mut session = Session::new(config.clone()).unwrap();
  session.resume().unwrap();
  let model = ShellModel { calls: Default::default(), command: "printf integrated".into() };
  let result =
    wish_core::executor::run(&model, &mut session, &shell, &ExecutionControl::new(), |_| {})
      .await
      .unwrap();
  assert!(matches!(result, RunOutcome::Completed));
  let mut session = Session::new(config).unwrap();
  session.resume().unwrap();
  let control = ExecutionControl::new();
  let interrupt = control.clone();
  let timer = tokio::spawn(async move {
    tokio::time::sleep(Duration::from_millis(40)).await;
    interrupt.cancel();
  });
  let model = ShellModel { calls: Default::default(), command: "printf before; sleep 5".into() };
  let result =
    wish_core::executor::run(&model, &mut session, &shell, &control, |_| {}).await.unwrap();
  timer.await.unwrap();
  assert!(matches!(result, RunOutcome::Interrupted), "{result:?}");
  assert!(session.build_request().unwrap().conversation.iter().any(|message| matches!(message,
    wish_core::protocol::Message::ToolResult { content, .. } if content["status"] == "cancelled" || content["output"]["return_reason"] == "interrupted" || content["message"].as_str().is_some_and(|message|message.contains("interrupted")))));
  shell.tasks().shutdown().await.unwrap();
}

async fn windows_operations(root: &Path) {
  let shell = setup(root).await;
  let control = ExecutionControl::new();
  eprintln!("Windows: runtime ready");
  let result = call(
    &shell,
    json!({"command":"echo hello & echo err 1>&2 & exit /b 7", "timeout":5}),
    &control,
  )
  .await;
  eprintln!("Windows: first result {result}");
  assert_eq!(result["process"]["exit_code"], 7);
  assert!(result["text"].as_str().unwrap().contains("hello"));
  assert!(result["text"].as_str().unwrap().contains("err"));
  let (result, _) = edit(&shell, json!({"command":"echo value>\"file with spaces.txt\" & type \"file with spaces.txt\"", "diff":[root.join("file with spaces.txt")], "check_diff":true}), &control).await;
  assert_eq!(result["process"]["exit_code"], 0);
  assert!(root.join("file with spaces.txt").exists());
  assert_eq!(result["edits"][0]["status"], "complete");
  assert!(result["edits"][0]["diff"].as_str().unwrap().contains("+value"));
  eprintln!("Windows: quoting passed");
  let helper = std::env::current_exe().unwrap().display().to_string();
  let command = format!("\"{helper}\" helper stdin");
  let result = call(
    &shell,
    json!({"command":command, "data":"first", "interactive":true,"timeout":0}),
    &control,
  )
  .await;
  let written = call(
    &shell,
    json!({"operation":"write","execution_id":result["execution_id"],"data":"second","close":true}),
    &control,
  )
  .await;
  assert_eq!(written["write"]["accepted_bytes"], 6);
  eprintln!("Windows: write result {written}");
  let done = poll_until_done(&shell, &result["execution_id"]).await;
  assert_eq!(done["text"], "firstsecond");
  eprintln!("Windows: stdin passed");
  let child_path = root.join("child_must_stop.txt");
  let command = format!("\"{helper}\" helper tree \"{}\"", child_path.display());
  let started = call(&shell, json!({"command":command,"timeout":0}), &control).await;
  // Wait until the nested child was actually started before killing its job.
  loop {
    let result = call(
      &shell,
      json!({"operation":"poll","execution_id":started["execution_id"],"wait_ms":50}),
      &control,
    )
    .await;
    if result["text"].as_str().unwrap().contains("ready") {
      break;
    }
    assert_eq!(result["process"]["status"], "running", "{result}");
  }
  let result = call(
    &shell,
    json!({"operation":"kill","execution_id":started["execution_id"],"mode":"force"}),
    &control,
  )
  .await;
  assert_eq!(result["process"]["status"], "killed");
  tokio::time::sleep(Duration::from_millis(650)).await;
  assert!(!child_path.exists());
  shell.tasks().shutdown().await.unwrap();
}

/// A shell_edit call: the model-facing output and, when diffs were withheld, the metadata.
async fn edit(shell: &ShellTool, mut arguments: Value, control: &ExecutionControl) -> (Value, Value) {
  let paths = arguments.as_object_mut().unwrap().remove("diff").unwrap();
  arguments["edit"] = paths;
  let call = ToolCall { call_id: "edit".into(), name: "shell".into(), arguments };
  match shell.execute(&call, control).await {
    ToolOutcome::Success(output) => (output, Value::Null),
    ToolOutcome::SuccessWithMetadata { output, metadata } | ToolOutcome::Report { output, metadata, .. } => (output, metadata),
    ToolOutcome::Failed(message) => (serde_json::from_str(&message).unwrap(), Value::Null),
    outcome => panic!("{outcome:?}"),
  }
}
async fn edit_files(root: &Path) {
  let shell = setup(root).await;
  let control = ExecutionControl::new();
  let path = root.join("edited.txt");
  let checked = |command: &str| json!({"command":command, "diff":[&path], "check_diff":true});
  let (created, _) = edit(&shell, checked("printf 'first\nsecond\n' > edited.txt"), &control).await;
  assert_eq!(created["edits"][0]["status"], "complete");
  assert_eq!(created["edits"][0]["changed"], true);
  assert!(created["edits"][0]["diff"].as_str().unwrap().contains("+first\n+second\n"));
  let (modified, _) =
    edit(&shell, checked("printf 'first\nchanged\n' > edited.txt; exit 7"), &control).await;
  assert_eq!(modified["process"]["exit_code"], 7);
  let diff = modified["edits"][0]["diff"].as_str().unwrap();
  assert!(diff.contains("-second\n+changed\n"), "{diff}");
  let (same, _) = edit(&shell, checked(":"), &control).await;
  assert_eq!(same["edits"][0]["changed"], false);
  assert_eq!(same["edits"][0]["diff"], "");
  let (removed, _) = edit(&shell, checked("rm edited.txt"), &control).await;
  assert!(removed["edits"][0]["diff"].as_str().unwrap().contains("-first\n-changed\n"));
  let (missing, _) = edit(&shell, checked(":"), &control).await;
  assert_eq!(missing["edits"][0]["changed"], false);
  tokio::fs::write(&path, b"line").await.unwrap();
  let (newline, _) = edit(&shell, checked("printf 'line\\n' > edited.txt"), &control).await;
  let diff = newline["edits"][0]["diff"].as_str().unwrap();
  assert!(diff.contains("-line\n\\ No newline at end of file\n+line\n"), "{diff}");

  // Without check_diff the model sees whether each file changed; the diff is metadata only.
  let other = root.join("other.txt");
  let (hidden, metadata) = edit(
    &shell,
    json!({"command":"printf one > edited.txt; printf two > other.txt", "diff":[&path, &other]}),
    &control,
  )
  .await;
  assert_eq!(hidden["edits"].as_array().unwrap().len(), 2);
  for (index, file) in [&path, &other].into_iter().enumerate() {
    assert_eq!(hidden["edits"][index]["path"], json!(file));
    assert_eq!(hidden["edits"][index]["changed"], true);
    assert!(hidden["edits"][index].get("diff").is_none(), "{hidden}");
    assert!(metadata["edits"][index]["diff"].as_str().unwrap().starts_with("--- "));
  }
  assert!(metadata["edits"][1]["diff"].as_str().unwrap().contains("+two"));

  // An edit waits for its command to exit, well past the start soft timeout, and never
  // leaves diffs behind for a later poll to reveal.
  tokio::fs::remove_file(&path).await.unwrap();
  let (waited, _) = edit(&shell, checked("sleep 0.2; printf final > edited.txt"), &control).await;
  assert_eq!(waited["process"]["status"], "exited");
  assert_eq!(waited["return_reason"], "exited");
  let diff = waited["edits"][0]["diff"].as_str().unwrap();
  assert!(diff.contains("+final\n\\ No newline at end of file"), "{diff}");
  let polled =
    call(&shell, json!({"operation":"poll", "execution_id":waited["execution_id"]}), &control)
      .await;
  assert!(polled.get("edits").is_none() && polled.get("edit").is_none(), "{polled}");

  // A failed final read must not hide the command's output or exit status.
  let (failed, _) =
    edit(&shell, checked("rm edited.txt; mkdir edited.txt; printf output"), &control).await;
  assert_eq!(failed["text"], "output");
  assert_eq!(failed["edits"][0]["status"], "failed");
  tokio::fs::remove_dir(&path).await.unwrap();
  for arguments in [
    json!({"command":"touch must_not_run", "diff":["relative.txt"]}),
    json!({"command":"touch must_not_run", "diff":[root]}),
    json!({"command":"touch must_not_run", "diff":[]}),
    json!({"command":"touch must_not_run"}),
    json!({"command":"touch must_not_run", "diff":[&path], "timeout":5}),
    json!({"command":"touch must_not_run", "diff":[&path], "interactive":true}),
  ] {
    let call = ToolCall { call_id: "invalid-edit".into(), name: "shell_edit".into(), arguments };
    let outcome = shell.execute(&call, &control).await;
    assert!(matches!(outcome, ToolOutcome::Failed(_)), "{outcome:?}");
    assert!(!root.join("must_not_run").exists());
  }
  // shell_start no longer takes a file to diff.
  let call = ToolCall {
    call_id: "start-edit".into(),
    name: "shell_start".into(),
    arguments: json!({"command":"touch must_not_run", "edit":path}),
  };
  assert!(matches!(shell.execute(&call, &control).await, ToolOutcome::Failed(_)));
  assert!(!root.join("must_not_run").exists());

  tokio::fs::write(&path, b"binary\0").await.unwrap();
  let (binary, _) = edit(&shell, checked("printf text > edited.txt"), &control).await;
  assert_eq!(binary["edits"][0]["binary"], true);
  assert_eq!(binary["edits"][0]["changed"], true);
  assert!(binary["edits"][0]["diff"].is_null());

  // Interruption stops the command and still reports what it changed.
  let interrupt = ExecutionControl::new();
  let cancel = interrupt.clone();
  let watched = path.clone();
  let task = tokio::spawn(async move {
    while tokio::fs::read(&watched).await.ok().as_deref() != Some(b"partial".as_slice()) {
      tokio::time::sleep(Duration::from_millis(10)).await;
    }
    cancel.cancel();
  });
  let (stopped, _) =
    edit(&shell, checked("printf partial > edited.txt; sleep 5; printf late > edited.txt"), &interrupt)
      .await;
  task.await.unwrap();
  assert_eq!(stopped["return_reason"], "interrupted");
  assert_eq!(stopped["process"]["status"], "killed");
  assert!(stopped["edits"][0]["diff"].as_str().unwrap().contains("+partial"));
  shell.tasks().shutdown().await.unwrap();
}

async fn task_lifecycle(root:&Path) {
  let shell=setup(root).await;
  let command=|text:&str,timeout:Option<f64>|ToolCall{call_id:"simple".into(),name:"shell".into(),arguments:json!({"command":text,"timeout":timeout})};
  // Foreground commands exceed the old soft timeout and inline threshold without backgrounding.
  let outcome=shell.execute(&command("sleep 0.12; printf finished",None),&ExecutionControl::new()).await;
  let ToolOutcome::Report { output, text, failed: false, .. }=outcome else {panic!("{outcome:?}")};
  assert_eq!(text,"finished");
  assert_eq!(output["return_reason"],"exited");assert_eq!(output["text"],"finished");
  let outcome=shell.execute(&command("printf before; sleep 5; touch late",Some(0.05)),&ExecutionControl::new()).await;
  let ToolOutcome::Report { output, failed: true, .. }=outcome else {panic!("{outcome:?}")};
  assert_eq!(output["return_reason"],"timeout");assert!(!root.join("late").exists());
  let outcome=shell.execute(&command("seq 1 3000",None),&ExecutionControl::new()).await;
  let ToolOutcome::Report { output, failed: false, .. }=outcome else {panic!("{outcome:?}")};
  assert_eq!(output["text"].as_str().unwrap().lines().count(),2000);
  assert!(output["text"].as_str().unwrap().ends_with("3000\n"));assert_eq!(output["truncated"],true);

  let owner=shell.clone();let control=ExecutionControl::new();let cancel=control.clone();
  let foreground=tokio::spawn(async move {owner.execute(&ToolCall{call_id:"detach".into(),name:"shell".into(),arguments:json!({"command":"sleep 0.4; printf detached"})},&control).await});
  let id=loop{
    let tasks=shell.tasks().list().unwrap();
    if let Some(task)=tasks["tasks"].as_array().unwrap().iter().find(|t|t["command"]=="sleep 0.4; printf detached") {break task["task_id"].as_str().unwrap().to_owned();}
    tokio::time::sleep(Duration::from_millis(5)).await;
  };
  shell.tasks().background(&id).await.unwrap();cancel.cancel();
  let ToolOutcome::Report { output, failed: false, .. }=foreground.await.unwrap() else {panic!("foreground was cancelled after detaching")};
  assert_eq!(output["return_reason"],"backgrounded");assert_eq!(output["task_id"],id);
  let output=poll_until_done(&shell,&json!(id)).await;assert_eq!(output["text"],"detached");
  shell.tasks().shutdown().await.unwrap();drop(shell);
  let reopened=setup(root).await;
  assert_eq!(reopened.tasks().show(&id).unwrap()["process"]["status"],"exited");
  assert_eq!(poll_until_done(&reopened,&json!(id)).await["text"],"detached");
  reopened.tasks().remove(&id).await.unwrap();assert!(reopened.tasks().show(&id).is_err());
  reopened.tasks().shutdown().await.unwrap();
  drop(reopened);
  // A saved running record must not resurrect a process after a server restart.
  let record_path = std::fs::read_dir(root.join("captures")).unwrap().filter_map(Result::ok)
    .map(|entry| entry.path().join("task.json")).find(|path| path.is_file()).unwrap();
  let mut record:Value=serde_json::from_slice(&std::fs::read(&record_path).unwrap()).unwrap();
  record["process"]["status"]="running".into();
  let interrupted_id=record["task_id"].as_str().unwrap().to_owned();
  std::fs::write(&record_path,serde_json::to_vec(&record).unwrap()).unwrap();
  let recovered=setup(root).await;
  assert_eq!(recovered.tasks().show(&interrupted_id).unwrap()["process"]["status"],"interrupted");
  assert!(!recovered.tasks().is_running(&interrupted_id));
  recovered.tasks().shutdown().await.unwrap();
}
