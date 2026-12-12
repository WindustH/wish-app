//! A filter process is reused, never an Agent Script worker. Fresh Context (including
//! realm, loader, job queue) per evaluation. No JS objects cross requests.
use serde_json::Value;
use std::{io, process::Stdio, time::Duration};
use tokio::{
  io::{AsyncBufReadExt, AsyncWriteExt, BufReader},
  process::{Child, ChildStdin, ChildStdout, Command},
};
struct Worker {
  child: Child,
  input: ChildStdin,
  output: BufReader<ChildStdout>,
  uses: u32,
}
impl Worker {
  fn start() -> io::Result<Self> {
    let mut child = Command::new(std::env::current_exe()?)
      .arg("--filter-worker")
      .current_dir("/")
      .env_clear()
      .stdin(Stdio::piped())
      .stdout(Stdio::piped())
      .stderr(Stdio::null())
      .kill_on_drop(true)
      .spawn()?;
    Ok(Self {
      input: child.stdin.take().unwrap(),
      output: BufReader::new(child.stdout.take().unwrap()),
      child,
      uses: 0,
    })
  }
  async fn test(&mut self, code: &str, event: Value) -> io::Result<bool> {
    let mut request = serde_json::to_vec(&(code, event))?;
    request.push(b'\n');
    self.input.write_all(&request).await?;
    let mut line = String::new();
    self.output.read_line(&mut line).await?;
    self.uses += 1;
    match line.as_str() {
      "1\n" => Ok(true),
      "0\n" => Ok(false),
      _ => Err(io::Error::other("filter threw or did not return a boolean")),
    }
  }
}
#[derive(Default)]
pub(super) struct Pool(Option<Worker>);
impl Pool {
  pub fn warm(&self) -> bool {
    self.0.is_some()
  }
  pub async fn test(&mut self, code: &str, event: Value) -> Result<bool, String> {
    if code.is_empty() {
      return Ok(true);
    }
    if !crate::application::script::AVAILABLE {
      return Err("isolated filters unavailable".into());
    }
    let mut w = match self.0.take() {
      Some(w) => w,
      None => Worker::start().map_err(|e| e.to_string())?,
    };
    let result = tokio::time::timeout(
      Duration::from_millis(if w.uses == 0 { 750 } else { 150 }),
      w.test(code, event),
    )
    .await
    .map_err(|_| "filter timed out")?
    .map_err(|e| e.to_string())?;
    if w.uses < 2048 && w.child.try_wait().ok() == Some(None) {
      self.0 = Some(w)
    }
    Ok(result)
  }
}
