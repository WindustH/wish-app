//! Sound 1.0.25: inline WAV auditions; completed clips use signed Sediment resource links.
//! No raw server text, file links, or credentials may be returned to the caller.
use super::{Action, Failure, Proxy, Value, json, voice};
use crate::protocol::attempt::{Call, Limits, Method, Transport};
use base64::Engine;
use std::time::Duration;

#[derive(Default)]
pub(crate) struct ResultData {
  pub output: Value,
  pub task: Option<String>,
  pub wav: Option<Vec<u8>>,
  pub state: Option<Vec<u8>>,
}
pub(super) fn task_id(id: &str) -> bool {
  id.strip_prefix("ag_").or_else(|| id.strip_prefix("audiogen_")).is_some_and(|s| {
    s.len() == 32 && s.bytes().all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
  })
}
fn metadata(result: &Value) -> Value {
  if result["structuredContent"].is_object() {
    return result["structuredContent"].clone();
  }
  result["content"]
    .as_array()
    .into_iter()
    .flatten()
    .filter_map(|v| v["text"].as_str())
    .find_map(|s| serde_json::from_str(s).ok())
    .unwrap_or_default()
}
fn valid_wav(bytes: &[u8]) -> bool {
  bytes.len() > 44 && bytes.starts_with(b"RIFF") && bytes.get(8..12) == Some(b"WAVE")
}
fn file(link: &Value) -> Option<(bool, usize, reqwest::Url)> {
  if link["type"] != "resource_link" || !link["uri"].as_str()?.starts_with("sediment://") {
    return None;
  }
  let (stem, suffix) = link["name"].as_str()?.rsplit_once('.')?;
  let (duration, sig) = stem.rsplit_once("s-")?;
  let duration = duration.strip_prefix("sound-").or_else(|| duration.strip_prefix("music-"))?;
  if duration.len() > 6
    || !duration.bytes().all(|c| c.is_ascii_digit() || c == b'.')
    || !duration.parse::<f64>().is_ok_and(|s| s > 0. && s <= 180.)
    || sig.len() != 12
    || !sig.bytes().all(|c| c.is_ascii_hexdigit())
  {
    return None;
  }
  let (wav, max) = match (link["mimeType"].as_str()?, suffix) {
    ("audio/wav", "wav") => (true, 116_000_000),
    ("application/octet-stream", "dat" | "latents") => (false, 10 * 1024 * 1024),
    _ => return None,
  };
  let size = usize::try_from(link["size"].as_u64()?).ok()?;
  let url =
    crate::extensions::shared::urls::validate_url(link["_meta"]["openai/downloadUrl"].as_str()?)
      .ok()?;
  let shard = url.host_str()?.strip_suffix(".oaiusercontent.com")?.strip_prefix("sdmnt")?;
  if size == 0
    || size > max
    || url.as_str().len() > 8192
    || url.scheme() != "https"
    || url.port().is_some()
    || url.fragment().is_some()
    || shard.is_empty()
    || !shard.bytes().all(|c| c.is_ascii_alphanumeric())
  {
    return None;
  }
  Some((wav, size, url))
}
async fn download(url: reqwest::Url, size: usize, proxy: Proxy) -> Option<Vec<u8>> {
  let limits =
    Limits { max_response_bytes: size, total: Duration::from_secs(90), ..Default::default() };
  let transport = crate::transport::ReqwestTransport::new(limits, proxy).ok()?;
  let (_, transport) = crate::extensions::shared::artifacts::destination(
    &transport,
    url.as_str(),
    "https://chatgpt.com",
  )
  .ok()?;
  let reply = transport
    .execute(&Call {
      method: Method::Get,
      url: url.into(),
      headers: vec![],
      body: bytes::Bytes::new(),
    })
    .await
    .ok()?;
  (reply.status == 200 && reply.body.len() == size).then_some(reply.body)
}
pub(super) async fn decode(
  result: Value,
  action: &Action,
  proxy: Proxy,
) -> Result<ResultData, Failure> {
  let meta = metadata(&result);
  let code = meta["code"].as_str().or_else(|| meta["error"]["code"].as_str()).unwrap_or_default();
  let status = meta["status"].as_str().unwrap_or_default();
  if matches!(code, "moderation_blocked" | "content_policy_violation") || status == "blocked" {
    return Err("Sound blocked this clip.".into());
  }
  if code == "resource_exhausted" {
    return Err("Sound is busy or rate limited. Do not retry.".into());
  }
  if matches!(status, "failed" | "error" | "cancelled" | "expired")
    || (result["isError"] == true && !matches!(status, "unknown" | "unconfirmed" | "pending"))
  {
    return Err("Sound reported an error. Stop; do not retry.".into());
  }
  let mut data = ResultData::default();
  if let Action::Voices { filter, page } = action {
    let keyword = filter.as_deref().unwrap_or_default().trim().to_lowercase();
    let page = page.unwrap_or(1);
    let voices = meta["voices"]
      .as_array()
      .ok_or("invalid Sound voice catalog")?
      .iter()
      .filter_map(|v| {
        let id = v["voice_id"].as_str().filter(|id| voice(id))?;
        let text = v["description"].as_str()?;
        if !text.to_lowercase().contains(&keyword) {
          return None;
        }
        Some(json!({"voice_id":id,"description":text.chars().take(640).collect::<String>()}))
      })
      .collect::<Vec<_>>();
    data.output = json!({"page":page,"total":voices.len(),"items":voices.iter().skip((page as usize-1).saturating_mul(10)).take(10).collect::<Vec<_>>()});
    return Ok(data);
  }
  let content = result["content"].as_array().map(Vec::as_slice).unwrap_or_default();
  if let Some(bytes) = content
    .iter()
    .filter(|b| b["type"] == "audio" && b["mimeType"] == "audio/wav")
    .find_map(|v| v["data"].as_str())
    .and_then(|b| base64::engine::general_purpose::STANDARD.decode(b).ok())
    .filter(|b| valid_wav(b))
  {
    data.wav = Some(bytes)
  }
  if matches!(action, Action::Preview { .. }) {
    if data.wav.is_none() {
      return Err("Sound did not return a playable voice preview".into());
    }
    data.output = json!({"status":"preview"});
    return Ok(data);
  }
  data.task = meta["task_id"].as_str().filter(|id| task_id(id)).map(str::to_owned);
  if matches!(status, "pending" | "unknown" | "unconfirmed") {
    if data.task.is_none() && !matches!(action, Action::Status { .. }) {
      return Err(Failure::Unknown("Missing Sound receipt. Do not resubmit.".into()));
    }
    let wait = meta["retry_after_seconds"]
      .as_u64()
      .or_else(|| meta["poll_after_seconds"].as_u64())
      .unwrap_or(15)
      .max(1);
    data.output = json!({"status":status,"wait_seconds":wait,"next":"Never regenerate. Use status with this receipt and service after waiting. Poll only pending jobs; check unknown once. Stop on errors."});
    return Ok(data);
  }
  let mut seen = [false, false];
  for (wav, size, url) in content.iter().filter_map(file) {
    if std::mem::replace(&mut seen[wav as usize], true) {
      continue;
    }
    if let Some(bytes) = download(url, size, proxy.clone()).await {
      if wav {
        if valid_wav(&bytes) {
          data.wav = Some(bytes)
        }
      } else {
        data.state = Some(bytes)
      }
    }
  }
  if data.wav.is_none() && data.task.is_none() && !matches!(action, Action::Status { .. }) {
    return Err(Failure::Unknown("No playable Sound result or receipt. Do not resubmit.".into()));
  }
  data.output = if data.wav.is_some() {
    json!({"status":"complete","continuation_saved":data.state.is_some()})
  } else {
    json!({"status":"missing_audio","next":"Could not save the WAV. Check status once, do not regenerate."})
  };
  Ok(data)
}

#[cfg(test)]
#[path = "../../../../tests/rust/sound_delivery.rs"]
mod tests;
