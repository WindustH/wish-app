//! Common operations need only a positional argument, not a supplier schema.
use serde_json::{Value, json};
const SEARCH: &str =
  "wish websearch 'query' [--service ID]\nExample: wish websearch 'Rust documentation'";
const FETCH: &str = "wish webfetch URL [--service ID]\nwish webfetch --cursor CURSOR --service ID\nExample: wish webfetch 'https://example.org/'";
const IMAGE: &str = "wish image generate 'prompt' [--reference BLOB_ID ...] [--service ID]\nRepeat --reference for multiple inputs. Paid: do not resubmit an unknown outcome.\nExample: wish image generate 'A paper crane'";
const EXTRA: &str = "Uses the first compatible enabled service in settings order. For advanced options: wish extension --help";

pub async fn run(command: &str, args: Vec<String>) -> i32 {
  let (name, key, help) = match command {
    "websearch" => ("websearch", "query", SEARCH),
    "webfetch" => ("webfetch", "url", FETCH),
    "image" => ("image_generate", "prompt", IMAGE),
    _ => unreachable!(),
  };
  if args.is_empty() || args.iter().any(|v| matches!(v.as_str(), "-h" | "--help")) {
    println!("{help}\n{EXTRA}");
    return 0;
  }
  let Some(input) = parse(key, &args) else {
    eprintln!("Invalid arguments. {help}");
    return 2;
  };
  super::tool_commands::run(name, vec!["--json".into(), input.to_string()]).await
}

fn parse(key: &str, args: &[String]) -> Option<Value> {
  let mut args = args.iter().map(String::as_str);
  if key == "prompt" && args.next()? != "generate" {
    return None;
  }
  let mut input = json!({});
  let mut refs = Vec::new();
  while let Some(arg) = args.next() {
    let next = |v: &str| !v.starts_with("--") && !v.trim().is_empty();
    match arg {
      "--service" if input.get("service").is_none() => {
        input["service"] = json!(args.next().filter(|v| next(v))?)
      }
      "--reference" if key == "prompt" => refs.push(args.next().filter(|v| next(v))?),
      "--cursor" if key == "url" && input.get("cursor").is_none() => {
        input["cursor"] = json!(args.next().filter(|v| next(v))?)
      }
      v if next(v) && input.get(key).is_none() => input[key] = json!(v),
      _ => return None,
    }
  }
  if !refs.is_empty() {
    input["reference_images"] = json!(refs);
  }
  if input.get("cursor").is_some() {
    if input.get("url").is_some() || input.get("service").is_none() {
      return None;
    }
  } else {
    input.get(key)?;
  }
  Some(input)
}
