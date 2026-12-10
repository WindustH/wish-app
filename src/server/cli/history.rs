//! History CLI grammar; execution uses the existing session tool bridge.
use serde_json::{Value, json};

const HELP: &str = include_str!("help/history.txt");

pub async fn run(mut args: Vec<String>) -> i32 {
  if args.is_empty() || matches!(args[0].as_str(), "--help" | "-h" | "help") {
    println!("{HELP}");
    return 0;
  }
  let structured = args.first().is_some_and(|arg| arg == "--output-json");
  if structured {
    args.remove(0);
    if args.is_empty() {
      println!("{HELP}");
      return 0;
    }
  }
  let operation = args.remove(0);
  let name = match operation.as_str() {
    "read" => "history_read",
    "query" => "history_query",
    _ => {
      eprintln!("wish history: expected read or query; use --help");
      return 2;
    }
  };
  if args.first().is_some_and(|arg| arg == "--output-json") {
    args.remove(0);
  }
  if args.iter().any(|arg| matches!(arg.as_str(), "--help" | "-h")) {
    println!("{HELP}");
    return 0;
  }
  // Forward raw --schema, --stdin, or --json directly to tool_commands.
  if matches!(args.first().map(String::as_str), Some("--schema" | "--stdin" | "--json")) {
    return super::tool_commands::run(name, args).await;
  }
  match build_args(operation.as_str(), &args) {
    Ok(value) => super::tool_commands::run(name, vec!["--json".into(), value.to_string()]).await,
    Err(message) => {
      eprintln!("wish history: {message}\n{HELP}");
      2
    }
  }
}

fn next_value<'a>(iter: &mut std::slice::Iter<'a, String>, flag: &str) -> Result<&'a str, String> {
  iter.next().map(String::as_str).ok_or_else(|| format!("missing value for {flag}"))
}

fn parse_u64(raw: &str, flag: &str) -> Result<u64, String> {
  raw.parse::<u64>().map_err(|_| format!("{flag} must be a non-negative integer"))
}

fn parse_i64(raw: &str, flag: &str) -> Result<i64, String> {
  raw.parse::<i64>().map_err(|_| format!("{flag} must be an integer"))
}

fn build_args(operation: &str, args: &[String]) -> Result<Value, String> {
  let mut body = serde_json::Map::new();
  let mut iter = args.iter();
  match operation {
    "query" => {
      while let Some(arg) = iter.next() {
        match arg.as_str() {
          "--session" | "-s" => {
            body.insert("session".into(), json!(next_value(&mut iter, arg)?));
          }
          "--from" | "--anchor" => {
            body.insert("anchor".into(), json!(next_value(&mut iter, arg)?));
          }
          "--compaction" => {
            body.insert("compaction".into(), json!(parse_i64(next_value(&mut iter, arg)?, arg)?));
          }
          "--before" => {
            body.insert("direction".into(), json!("before"));
          }
          "--after" => {
            body.insert("direction".into(), json!("after"));
          }
          "--all" => {
            body.insert("filter".into(), json!({}));
          }
          "--messages" => {
            body.insert("filter".into(), json!({"kind": "message"}));
          }
          "--limit" | "-n" => {
            body.insert("limit".into(), json!(parse_u64(next_value(&mut iter, arg)?, arg)?));
          }
          "--order" => {
            body.insert("order".into(), json!(next_value(&mut iter, arg)?));
          }
          other => return Err(format!("unknown option `{other}`; use --json for full filters")),
        }
      }
    }
    "read" => {
      while let Some(arg) = iter.next() {
        match arg.as_str() {
          "--session" | "-s" => {
            body.insert("session".into(), json!(next_value(&mut iter, arg)?));
          }
          "--from" | "--anchor" => {
            body.insert("anchor".into(), json!(next_value(&mut iter, arg)?));
          }
          "--compaction" => {
            body.insert("compaction".into(), json!(parse_i64(next_value(&mut iter, arg)?, arg)?));
          }
          "--offset" => {
            body.insert("offset".into(), json!(parse_i64(next_value(&mut iter, arg)?, arg)?));
          }
          "--before" => {
            body.insert("before".into(), json!(parse_u64(next_value(&mut iter, arg)?, arg)?));
          }
          "--after" => {
            body.insert("after".into(), json!(parse_u64(next_value(&mut iter, arg)?, arg)?));
          }
          other if !other.starts_with('-') && !body.contains_key("sequence") => {
            body.insert("sequence".into(), json!(parse_u64(other, "sequence")?));
          }
          other => return Err(format!("unknown option `{other}`; use --json for full options")),
        }
      }
    }
    _ => unreachable!(),
  }
  Ok(Value::Object(body))
}
