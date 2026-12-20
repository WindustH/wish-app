//! Model-facing task presentation. Durable process data stays in the structured result.
use serde_json::Value;

pub const MODEL_OUTPUT_BYTES: usize = 50 * 1024;
pub const MODEL_LINE_BYTES: usize = 2048;
const DIFF_BYTES: usize = 8 * 1024;

/// A UTF-8-safe prefix; its omitted suffix remains in the task's edit artifact.
fn prefix(text: &str, limit: usize) -> &str {
  let mut end = text.len().min(limit);
  while !text.is_char_boundary(end) {
    end -= 1;
  }
  &text[..end]
}

/// Returns true only when every unquoted top-level shell command segment invokes `wish ...`.
/// Standalone `wish` CLI commands (such as `wish history read`, `wish image_generate call`, or
/// `wish task poll`) emit structured JSON or explicitly polled raw slices and must not be
/// chopped mid-line.
fn is_pure_wish_command(command: &str) -> bool {
  let mut segments = Vec::new();
  let mut current = String::new();
  let mut in_single = false;
  let mut in_double = false;
  let mut escaped = false;
  let mut chars = command.chars().peekable();
  while let Some(ch) = chars.next() {
    if escaped {
      current.push(ch);
      escaped = false;
      continue;
    }
    if !in_single && ch == '\\' {
      escaped = true;
      current.push(ch);
      continue;
    }
    if !in_double && ch == '\'' {
      in_single = !in_single;
      current.push(ch);
      continue;
    }
    if !in_single && ch == '"' {
      in_double = !in_double;
      current.push(ch);
      continue;
    }
    if !in_single && !in_double {
      match ch {
        ';' | '\n' => {
          segments.push(std::mem::take(&mut current));
          continue;
        }
        '&' if chars.peek() == Some(&'&') => {
          chars.next();
          segments.push(std::mem::take(&mut current));
          continue;
        }
        '|' => {
          if chars.peek() == Some(&'|') {
            chars.next();
          }
          segments.push(std::mem::take(&mut current));
          continue;
        }
        _ => {}
      }
    }
    current.push(ch);
  }
  segments.push(current);
  let non_empty: Vec<_> = segments.iter().map(|s| s.trim()).filter(|s| !s.is_empty()).collect();
  !non_empty.is_empty()
    && non_empty.iter().all(|seg| seg.starts_with("wish ") || seg.starts_with("wish\t"))
}

/// Truncate individual overly long lines (e.g., minified JS/JSON/base64 matches) while
/// preserving line endings and normal lines verbatim.
fn cap_long_lines(text: &str, limit: usize) -> (String, usize, usize) {
  let mut out = String::with_capacity(text.len().min(MODEL_OUTPUT_BYTES));
  let mut truncated_lines = 0usize;
  let mut omitted_bytes = 0usize;
  for raw in text.split_inclusive('\n') {
    let (body, ending) = if let Some(stripped) = raw.strip_suffix("\r\n") {
      (stripped, "\r\n")
    } else if let Some(stripped) = raw.strip_suffix('\n') {
      (stripped, "\n")
    } else {
      (raw, "")
    };
    if body.len() > limit {
      let shown = prefix(body, limit);
      let omitted = body.len() - shown.len();
      truncated_lines += 1;
      omitted_bytes += omitted;
      out.push_str(shown);
      out.push_str(&format!("... [line truncated: {omitted} bytes omitted]"));
      out.push_str(ending);
    } else {
      out.push_str(raw);
    }
  }
  (out, truncated_lines, omitted_bytes)
}

pub fn render(output: &Value, include_diff: bool) -> String {
  render_inner(output, include_diff, false)
}

pub fn render_command(output: &Value, include_diff: bool, command: &str) -> String {
  let enforce_line_cap = output["encoding"] != "base64" && !is_pure_wish_command(command);
  render_inner(output, include_diff, enforce_line_cap)
}

fn render_inner(output: &Value, include_diff: bool, enforce_line_cap: bool) -> String {
  if let Some(tasks) = output["tasks"].as_array() {
    if tasks.is_empty() {
      return "No tasks.".into();
    }
    return tasks
      .iter()
      .map(|task| {
        format!(
          "{} [{}{}; {}] {}",
          task["task_id"].as_str().unwrap_or("?"),
          task["process"]["status"].as_str().unwrap_or("unknown"),
          task["process"]["exit_code"]
            .as_i64()
            .map(|code| format!(", exit {code}"))
            .unwrap_or_default(),
          if task["background"] == true { "background" } else { "foreground" },
          task["command"].as_str().unwrap_or_default()
        )
      })
      .collect::<Vec<_>>()
      .join("\n");
  }
  if let Some(id) = output["removed"].as_str() {
    return format!("Removed task {id}.");
  }
  let id = output["task_id"].as_str().or(output["execution_id"].as_str()).unwrap_or("unknown");
  let process = &output["process"];
  let mut notes = Vec::new();
  if let Some(command) = output["command"].as_str() {
    notes
      .push(format!("Task {id} [{}]\n{command}", process["status"].as_str().unwrap_or("unknown")));
    if let Some(path) = output["output_path"].as_str() {
      notes.push(format!("Output: {path}"));
    }
  }
  if let Some(error) = output["error"].as_str() {
    notes.push(format!("Task {id}: {error}"));
  }
  if output.get("return_reason").is_none()
    && matches!(process["status"].as_str(), Some("killed" | "interrupted" | "unknown"))
  {
    notes.push(format!("Task {id}: {}.", process["status"].as_str().unwrap()));
  }
  match output["return_reason"].as_str() {
    Some("backgrounded") => notes.push(format!(
      "Running in background. Task: {id}. Read new output with `wish task poll {id} --offset {}`.",
      output["next_offset"].as_u64().unwrap_or(0)
    )),
    Some("timeout") => notes.push("Command timed out and was terminated.".into()),
    Some("interrupted") => notes.push("Command interrupted; partial output follows.".into()),
    _ if process["status"] == "running" => notes.push(format!(
      "Still running. Task: {id}. Read new output with `wish task poll {id} --offset {}`.",
      output["next_offset"].as_u64().unwrap_or(0)
    )),
    _ => {}
  }
  if let Some(code) = process["exit_code"].as_i64().filter(|code| *code != 0) {
    notes.push(format!("Command failed (exit code {code})."));
  }
  if let Some(signal) = process["term_signal"].as_i64()
    && !matches!(output["return_reason"].as_str(), Some("timeout" | "interrupted"))
  {
    notes.push(format!("Terminated by signal {signal}."));
  }
  if let Some(error) = process["error"].as_str() {
    notes.push(error.into());
  }
  if let Some(error) = process["initial_input_error"].as_str() {
    notes.push(format!("Input failed: {error}"));
  }
  if let Some(write) = output.get("write") {
    notes.push(format!(
      "Accepted {} bytes. Stdin {}.",
      write["accepted_bytes"],
      if write["stdin_available"] == true { "open" } else { "closed" }
    ));
    if write["interrupted"] == true {
      notes.push("Input interrupted; do not resend already accepted bytes.".into());
    }
    if write["timed_out"] == true {
      notes.push("Input timed out; do not resend already accepted bytes.".into());
    }
    if let Some(error) = write["error"].as_str() {
      notes.push(format!("Input failed: {error}"));
    }
  }
  let mut diff_budget = DIFF_BYTES;
  for edit in output["edits"].as_array().into_iter().flatten() {
    let path = edit["path"].as_str().unwrap_or("unknown file");
    if let Some(error) = edit["error"].as_str() {
      notes.push(format!("Could not check changes in {path}: {error}"));
    } else if edit["status"] == "pending" {
      notes.push(format!("Changes pending: {path}"));
    } else {
      notes.push(format!(
        "{}: {path}{}",
        if edit["changed"] == true { "Modified" } else { "Unchanged" },
        if edit["binary"] == true { " (binary)" } else { "" }
      ));
      if include_diff && let Some(diff) = edit["diff"].as_str().filter(|diff| !diff.is_empty()) {
        let bounded = prefix(diff, diff_budget);
        let end = bounded.split_inclusive('\n').take(160).map(str::len).sum::<usize>();
        let shown = &bounded[..end];
        diff_budget -= shown.len();
        if !shown.is_empty() {
          notes.push(shown.into());
        }
        if shown.len() < diff.len() {
          notes.push(format!(
            "Diff truncated. Full edits: {}",
            output["edits_path"].as_str().unwrap_or("task record")
          ));
        }
      }
    }
  }
  // Very large edit lists must not consume the whole context. Their complete
  // structured records remain available in the artifact even without check_diff.
  let joined = notes.join("\n\n");
  if (joined.len() > 16 * 1024 || joined.lines().count() > 400)
    && output.get("edits_path").is_some()
  {
    let bounded = prefix(&joined, 16 * 1024);
    let end = bounded.split_inclusive('\n').take(400).map(str::len).sum::<usize>();
    notes = vec![format!(
      "{}\n\n[More edit details: {}]",
      &bounded[..end],
      output["edits_path"].as_str().unwrap_or_default()
    )];
  }
  let text = output["text"].as_str().unwrap_or_default();
  let note_bytes: usize = notes.iter().map(|note| note.len() + 2).sum();
  let budget = MODEL_OUTPUT_BYTES.saturating_sub(note_bytes + 1024);
  let line_budget =
    2000usize.saturating_sub(notes.iter().map(|note| note.lines().count() + 2).sum::<usize>() + 20);
  let lines: Vec<_> = text.split_inclusive('\n').collect();
  let omitted_lines_bytes: usize =
    lines[..lines.len().saturating_sub(line_budget)].iter().map(|line| line.len()).sum();
  let mut start = text.len().saturating_sub(budget).max(omitted_lines_bytes);
  while !text.is_char_boundary(start) {
    start += 1;
  }
  let raw_text = &text[start..];
  if output["truncated"] == true || start > 0 {
    let total = output["output_bytes"].as_u64().unwrap_or(0);
    let offset = output["start_offset"].as_u64().unwrap_or(0) + start as u64;
    notes.push(format!("Output truncated: showing bytes {offset}..{} of {total}. Full output: {}. Read the omitted beginning with `wish task poll {id} --offset 0 --max-bytes 8192`, or search the output file.", offset + raw_text.len() as u64, output["output_path"].as_str().unwrap_or("unknown")));
  } else if output.get("output_notice").is_some() {
    notes.push(format!(
      "More output available. Full output: {}. Continue with `wish task poll {id} --offset {}`.",
      output["output_path"].as_str().unwrap_or("unknown"),
      output["next_offset"]
    ));
  }
  let text: std::borrow::Cow<'_, str> = if enforce_line_cap {
    let (capped, truncated_lines, omitted_bytes) = cap_long_lines(raw_text, MODEL_LINE_BYTES);
    if truncated_lines > 0 {
      notes.push(format!(
        "{truncated_lines} long {} truncated (per-line limit {MODEL_LINE_BYTES} bytes; {omitted_bytes} bytes omitted). Full output: {}.",
        if truncated_lines == 1 { "line" } else { "lines" },
        output["output_path"].as_str().unwrap_or("unknown"),
      ));
      std::borrow::Cow::Owned(capped)
    } else {
      std::borrow::Cow::Borrowed(raw_text)
    }
  } else {
    std::borrow::Cow::Borrowed(raw_text)
  };
  if output["lossy"] == true {
    notes.push(
      "Some output bytes could not be decoded; the original bytes remain in the output file."
        .into(),
    );
  }
  if output["encoding"] == "base64" {
    notes.push("Output encoding: base64.".into());
  }
  if notes.is_empty() && text.is_empty() {
    return "Completed successfully (no output).".into();
  }
  if notes.is_empty() {
    return text.into_owned();
  }
  if text.is_empty() {
    return notes.join("\n\n");
  }
  format!("{}\n\n{text}", notes.join("\n\n"))
}

use crate::{
  session::ToolOutcome,
  task::{ForegroundResult, TaskError},
};
/// The outcome a shell error reports: an interruption cancels, and a lost process leaves the
/// outcome unknown.
impl From<TaskError> for ToolOutcome {
  fn from(error: TaskError) -> Self {
    match error {
      TaskError::Interrupted => ToolOutcome::Cancelled,
      TaskError::Unknown(message) => ToolOutcome::Unknown(message),
      error => ToolOutcome::Failed(error.to_string()),
    }
  }
}

/// Render the captured result without changing its durable data.
pub fn foreground(result: ForegroundResult, check_diff: bool) -> ToolOutcome {
  ToolOutcome::Report {
    text: render_command(&result.output, check_diff, &result.command),
    output: result.output,
    metadata: serde_json::json!({"edits":result.edits}),
    failed: result.failed,
  }
}
pub fn operation(result: Result<serde_json::Value, TaskError>) -> ToolOutcome {
  match result {
    Ok(output) => ToolOutcome::Report {
      text: render(&output, false),
      output,
      metadata: serde_json::Value::Null,
      failed: false,
    },
    Err(error) => error.into(),
  }
}

// Only the display copy may refer to another field. The model's input is always
// self-contained, including after a task is removed or a session is exported.
// Compare *after* aliasing. Never infer the raw output by reversing aliases or
// parsing notes. Keep a distinct snapshot if any byte differs.
pub(crate) fn compact_display(name: &str, outcome: &mut ToolOutcome) {
  if !matches!(name, "shell" | "shell_edit") {
    return;
  }
  let ToolOutcome::Report { text, output, .. } = outcome else { return };
  let Some(raw) = output["text"].as_str() else { return };
  if raw.len() >= 24 && text.ends_with(raw) {
    let start = text.len() - raw.len();
    if let Some(fields) = output.as_object_mut() {
      fields.shift_remove("text");
      fields.insert("text_from_model".into(), start.into());
    }
  }
}

pub(crate) fn display_text(content: &Value) -> Option<&str> {
  let output = &content["output"];
  if let Some(text) = output["text"].as_str() {
    return Some(text);
  }
  let start = usize::try_from(output["text_from_model"].as_u64()?).ok()?;
  content["model_text"].as_str()?.get(start..)
}

/// Expand only the public copy, never the canonical message or provider request.
pub(crate) fn expand_display(message: &mut Value) {
  let Some(tool) = message.get_mut("ToolResult") else { return };
  if !matches!(tool["name"].as_str(), Some("shell" | "shell_edit")) {
    return;
  }
  let Some(content) = tool.get_mut("content") else { return };
  if content["output"].get("text").is_none()
    && let Some(raw) = display_text(content)
  {
    let text = Value::String(raw.to_owned());
    let fields = content["output"].as_object_mut().unwrap();
    fields.shift_remove("text_from_model");
    fields.insert("text".into(), text);
  }
}
