//! One command per capability, with optional discovery and supplier-specific arguments.
use crate::extensions::catalog::{self, Permission};
use serde_json::{Value, json};
const SEARCH: &str =
  "wish web_search 'query' [--service ID]\nExample: wish web_search 'Rust documentation'";
const FETCH: &str = "wish web_fetch URL [--service ID]\nwish web_fetch --cursor CURSOR --service ID\nExample: wish web_fetch 'https://example.org/'";
const AUDIO: &str = "wish audio_generate 'description' --seconds N [--service ID]
  Generate original sound effects, ambience or instrumental music (0.1–180 s, tenths).
wish audio_generate voices [--filter TEXT] [--page N]
wish audio_generate preview VOICE_ID
wish audio_generate 'delivery and setting' --seconds N --voice VOICE_ID --text 'speech'
wish audio_generate status RECEIPT
  Audition a catalog voice before using it. No voice cloning. Use --service ID to select the same ChatGPT account for each step. Status checks never render a new take. Never resubmit failed or uncertain requests.";
const IMAGE: &str = "wish image_generate 'prompt' [--reference RESOURCE_ID ...] [--service ID]\nRepeat --reference for multiple inputs. Paid: do not resubmit an unknown outcome.\nExample: wish image_generate 'A paper crane'";
pub async fn run(command: &str, args: Vec<String>) -> i32 {
  let (key, help, permission, tag) = match command {
    "web_search" => ("query", SEARCH, Permission::WebSearch, "search"),
    "web_fetch" => ("url", FETCH, Permission::WebFetch, "fetch"),
    "image_generate" => ("prompt", IMAGE, Permission::ImageGeneration, "image"),
    "audio_generate" => ("prompt", AUDIO, Permission::AudioGeneration, "audio"),
    _ => unreachable!(),
  };
  if args.is_empty()
    || args.iter().take_while(|v| *v != "--").any(|v| matches!(v.as_str(), "-h" | "--help"))
  {
    println!("{help}
Uses the first compatible enabled service in settings order. Use -- before a literal subcommand name.

wish {command} list [TAG ...]     List tools and service IDs. All optional tags must match.
wish {command} inspect TOOL       Show schema, examples and service capabilities.
wish {command} call TOOL --json '<arguments>'
wish {command} call TOOL --stdin
Inspect first. Set service in the JSON object to choose a specific service.");
    return 0;
  }
  let discover = |value: Value| {
    super::tool_commands::run_as(
      command,
      catalog::DISCOVERY_TOOL,
      vec!["--json".into(), value.to_string()],
    )
  };
  match args[0].as_str() {
    "list" if args[1..].iter().all(|arg| !arg.starts_with('-')) => {
      let tags =
        std::iter::once(tag).chain(args[1..].iter().map(String::as_str)).collect::<Vec<_>>();
      return discover(json!({"action":"search", "tags":tags})).await;
    }
    "inspect" | "call" if args.len() >= 2 => {
      let tool = &args[1];
      if !catalog::find(tool).is_some_and(|r| r.permission == permission) {
        eprintln!("wish {command}: unknown extension tool {tool}; see wish {command} list");
        return 2;
      }
      let input = &args[2..];
      if args[0] == "inspect" {
        if input.is_empty() {
          return discover(json!({"action":"inspect", "tool":tool})).await;
        }
      } else if input == ["--stdin"] || (input.len() == 2 && input[0] == "--json") {
        let mut forwarded = vec!["--output-json".into()];
        forwarded.extend_from_slice(input);
        return super::tool_commands::run_as(command, tool, forwarded).await;
      }
    }
    // Never interpret a malformed subcommand as a query or a paid prompt.
    "list" | "inspect" | "call" => {}
    _ => {
      let parsed = if command == "audio_generate" { audio(&args) } else { parse(key, &args) };
      if let Some(input) = parsed {
        return super::tool_commands::run(command, vec!["--json".into(), input.to_string()]).await;
      }
    }
  }
  eprintln!("wish {command}: invalid arguments; see wish {command} --help");
  2
}

fn parse(key: &str, args: &[String]) -> Option<Value> {
  let mut args = args.iter().map(String::as_str);
  let mut input = json!({});
  let mut refs = Vec::new();
  while let Some(arg) = args.next() {
    let next = |v: &str| !v.starts_with("--") && !v.trim().is_empty();
    match arg {
      "--" if input.get(key).is_none() && args.len() == 1 => {
        input[key] = json!(args.next().filter(|v| !v.trim().is_empty())?)
      }
      "--service" if input.get("service").is_none() => {
        input["service"] = json!(args.next().filter(|v| next(v))?)
      }
      "--reference" if key == "prompt" => refs.push(args.next().filter(|v| next(v))?),
      "--cursor" if key == "url" && input.get("cursor").is_none() => {
        input["cursor"] = json!(args.next().filter(|v| next(v))?)
      }
      "list" | "inspect" | "call" => return None,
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

fn audio(args: &[String]) -> Option<Value> {
  let mut args = args.iter().map(String::as_str);
  let mut input = json!({});
  match args.next()? {
    "voices" => input["action"] = json!("voices"),
    "preview" => {
      input["action"] = json!("preview");
      input["voice_id"] = json!(args.next()?);
    }
    "status" => {
      input["action"] = json!("status");
      input["receipt"] = json!(args.next()?);
    }
    "--" => input["prompt"] = json!(args.next()?),
    prompt if !prompt.starts_with('-') => input["prompt"] = json!(prompt),
    _ => return None,
  }
  while let Some(flag) = args.next() {
    let value = args.next().filter(|v| !v.starts_with("--") && !v.trim().is_empty())?;
    let (key, value) = match flag {
      "--seconds" => ("seconds", json!(value.parse::<f64>().ok()?)),
      "--service" => ("service", json!(value)),
      "--filter" => ("filter", json!(value)),
      "--page" => ("page", json!(value.parse::<u32>().ok()?)),
      "--voice" => ("voice_id", json!(value)),
      "--text" => ("text", json!(value)),
      _ => return None,
    };
    if input.get(key).is_some() {
      return None;
    }
    input[key] = value;
  }
  Some(input)
}
