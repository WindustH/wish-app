//! Positional convenience syntax over the same schema/executor as the Library tool.
use crate::application::library_tool::MAX_MENTION_LINE;
use serde_json::{Value, json};
const HELP: &str = include_str!("help/library.txt");
pub async fn run(args: Vec<String>) -> i32 {
  if args.is_empty() || args.iter().any(|arg| matches!(arg.as_str(), "--help" | "-h" | "help")) {
    println!("{HELP}");
    return 0;
  }
  let positional = if args[0] == "--output-json" { &args[1..] } else { &args[..] };
  if positional.is_empty() || positional[0].starts_with("--") {
    return super::tool_commands::run("library", args).await;
  }
  match arguments(positional) {
    Ok(value) => {
      let mut forwarded = args[..args.len() - positional.len()].to_vec();
      forwarded.extend(["--json".into(), value.to_string()]);
      super::tool_commands::run("library", forwarded).await
    }
    Err(error) => {
      eprintln!("wish library: {error}\n{HELP}");
      2
    }
  }
}
fn arguments(args: &[String]) -> Result<Value, &'static str> {
  let action = args[0].as_str();
  let mut value = json!({"action":action});
  let mut rest = args[1..].iter();
  if action != "list" {
    let source = rest.next().ok_or("file path or resource ID is required")?;
    match action {
      "add" | "link" | "symlink" => value["path"] = source.clone().into(),
      "website" => value["url"] = source.clone().into(),
      "mention" => value["source"] = source.clone().into(),
      "show" | "delete" | "update" => value["id"] = source.clone().into(),
      "unhide" | "hide" | "pin" | "unpin" => {
        value = json!({"action":"update","id":source});
        match action {
          "unhide" | "hide" => value["visible"] = (action == "unhide").into(),
          _ => value["pinned"] = (action == "pin").into(),
        }
      }
      _ => return Err("unknown action"),
    }
  }
  while let Some(option) = rest.next() {
    match option.as_str() {
      "--all" => value["all"] = true.into(),
      "--displayed" => value["all"] = false.into(),
      "--visible" => value["visible"] = true.into(),
      "--hidden" => value["visible"] = false.into(),
      "--pinned" => value["pinned"] = true.into(),
      "--unpinned" => value["pinned"] = false.into(),
      "--page" | "--start" | "--limit" => {
        value[&option[2..]] =
          rest.next().ok_or("missing number")?.parse::<u64>().map_err(|_| "invalid integer")?.into()
      }
      "--line" => {
        if action != "mention" {
          return Err("--line is only accepted by mention");
        }
        if value.get("line").is_some() {
          return Err("--line may only be specified once");
        }
        let raw = rest.next().ok_or("missing line number")?;
        let line = raw
          .parse::<u64>()
          .ok()
          .filter(|n| raw.bytes().all(|c| c.is_ascii_digit()) && (1..=MAX_MENTION_LINE).contains(n))
          .ok_or("line must be a decimal integer from 1 to 9007199254740991")?;
        value["line"] = line.into();
      }
      "--time" => {
        let time =
          rest.next().ok_or("missing seconds")?.parse::<f64>().map_err(|_| "invalid seconds")?;
        if !time.is_finite() || time < 0. {
          return Err("time must be finite non-negative seconds");
        }
        value["time"] = time.into();
      }
      "--label" | "--name" => {
        value[&option[2..]] = rest.next().ok_or("missing label/name")?.clone().into()
      }
      _ => return Err("unknown option"),
    }
  }
  if value.get("line").is_some() && (value.get("page").is_some() || value.get("time").is_some()) {
    return Err("--line cannot be combined with --page or --time");
  }
  Ok(value)
}
