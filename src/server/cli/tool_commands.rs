//! Small command-line adapters over the session capability bridge.
use super::client::{BridgeClient, Failure};
use serde_json::{Value, json};
pub async fn run(name: &str, args: Vec<String>) -> i32 {
  run_as(name, name, args).await
}
/// Keep diagnostics on the user-facing command even when the bridge target is a supplier.
pub(super) async fn run_as(command: &str, name: &str, args: Vec<String>) -> i32 {
  match execute(command, name, args).await {
    Ok(()) => 0,
    Err((code, message)) => {
      eprintln!("wish {command}: {message}");
      code
    }
  }
}
async fn execute(command: &str, name: &str, mut args: Vec<String>) -> Result<(), Failure> {
  let structured = args.first().is_some_and(|arg| arg == "--output-json");
  if structured {
    args.remove(0);
  }
  if args.is_empty() || args.iter().any(|arg| matches!(arg.as_str(), "--help" | "-h")) {
    println!(
      "{}",
      if name == "event" {
        r#"wish event list     Show your rules, inbox, policy and agent_permissions.
wish event --schema | --json '<arguments>' | --stdin
Example: wish event --json '{"action":"subscribe","rule":{"kind":"timer.fired","mode":"wake","after":600}}'
Only with the matching session grant in Built-in tools → Event:
  external:    wish event --json '{"action":"subscribe","rule":{"kind":"external.received","mode":"inbox"}}'
  issue_token: wish event --json '{"action":"rotate_token","id":"SUBSCRIPTION_ID"}'
  edit_policy: wish event --json '{"action":"policy","policy":{"allow_wake":true}}'
External tokens are sensitive and only returned on creation (if granted) or rotation. Rotation invalidates the old token.
POST /api/event-sources/{id}/events with the subscription bearer token, not a session token. Wake-ups may incur charges."#
      } else if name == "browser" {
        include_str!("help/browser.txt")
      } else if name == "blob" {
        include_str!("help/blob.txt")
      } else if name.starts_with("history_") {
        include_str!("help/history.txt")
      } else {
        include_str!("help/ask_user.txt")
      }
    );
    return Ok(());
  }
  let bridge = BridgeClient::from_environment(command)?;
  let url = bridge.url(&format!("commands/{name}"), &[])?;
  let output = if args == ["--schema"] {
    bridge.send(bridge.client.get(url)).await?
  } else {
    let arguments: Value = match args.first().map(String::as_str) {
      Some("--stdin") if args.len() == 1 => {
        let mut text = String::new();
        std::io::Read::read_to_string(&mut std::io::stdin(), &mut text)
          .map_err(|e| (2, e.to_string()))?;
        serde_json::from_str(&text).map_err(|e| (2, e.to_string()))?
      }
      Some("--json") if args.len() == 2 => {
        serde_json::from_str(&args[1]).map_err(|e| (2, e.to_string()))?
      }
      Some(value) if !value.starts_with("--") => match name {
        "event" if args == ["list"] => json!({"action":"list"}),
        "history_read" if args.len() == 1 => {
          json!({"sequence":value.parse::<u64>().map_err(|_| (2, "sequence must be a non-negative integer; use wish history --help".into()))?})
        }
        "ask_user" if args.len() == 1 => {
          serde_json::from_str(value).map_err(|e| (2, e.to_string()))?
        }
        _ => return Err((2, "use --json for additional options".into())),
      },
      _ => return Err((2, "invalid arguments; use --help".into())),
    };
    bridge
      .send(
        bridge
          .client
          .post(url)
          .header("Content-Type", "application/json")
          .body(arguments.to_string()),
      )
      .await?
  };
  if name == "web_fetch" && !structured && output.get("content").is_some() {
    println!(
      "{}\n{}\n{}",
      output["title"].as_str().unwrap_or_default(),
      output["url"].as_str().unwrap_or_default(),
      output["content"].as_str().unwrap_or_default()
    );
    if let Some(cursor) = output["next_cursor"].as_str() {
      println!("\n[Next cursor: {cursor}; service: {}]", output["provider"]);
    }
  } else if name == "ask_user" && output.get("status").is_some() && !structured {
    println!("{}", crate::tool::ask_user::render(&output));
  } else if let Some(text) = output.as_str().filter(|_| !structured) {
    println!("{text}");
  } else {
    println!("{}", format_json(&output));
  }
  Ok(())
}

/// Compact JSON with one line per element inside top-level `"items"` arrays,
/// keeping zero indentation overhead while avoiding huge single-line CLI output.
pub(super) fn format_json(value: &Value) -> String {
  if let Value::Object(map) = value
    && let Some(Value::Array(items)) = map.get("items")
    && !items.is_empty()
  {
    let mut out = String::from("{");
    for (index, (key, val)) in map.iter().enumerate() {
      if index > 0 {
        out.push(',');
      }
      out.push_str(&serde_json::to_string(key).unwrap());
      out.push(':');
      if key == "items" {
        out.push_str("[\n");
        for (item_idx, item) in items.iter().enumerate() {
          if item_idx > 0 {
            out.push_str(",\n");
          }
          out.push_str(&serde_json::to_string(item).unwrap());
        }
        out.push_str("\n]");
      } else {
        out.push_str(&serde_json::to_string(val).unwrap());
      }
    }
    out.push('}');
    return out;
  }
  serde_json::to_string(value).unwrap()
}
