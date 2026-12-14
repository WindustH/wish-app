use serde_json::{Value, json};
use std::{collections::VecDeque, sync::Mutex};
use wish_core::{client::Client, executor::model::CallResponse, protocol::{Request, Message}};
use wish_core::protocol::{
  attempt::{Call, Reply, ReplyStream, Transport, Limits, Method},
  endpoint::{AuthScheme, Credentials, Endpoint, google_oauth, antigravity},
  model_use::ModelUseProtocol,
  model_list::{self, ModelListProtocol, ModelListQuery},
  error::Error,
};

#[derive(Default)]
struct Mock {
  calls: Mutex<Vec<Call>>,
  replies: Mutex<VecDeque<Reply>>,
}
impl Mock {
  fn reply(&self, body: Value) {
    self.replies.lock().unwrap().push_back(Reply { status: 200, headers: vec![], body: body.to_string().into_bytes() });
  }
}
struct Stream { chunks: VecDeque<Vec<u8>> }
impl ReplyStream for Stream {
  fn get_status(&self) -> u16 { 200 }
  fn get_retry_after_ms(&self) -> Option<u64> { None }
  fn get_headers(&self) -> &[(String, String)] { &[] }
  fn get_limits(&self) -> Limits { Limits::default() }
  async fn next(&mut self) -> Result<Option<Vec<u8>>, Error> { Ok(self.chunks.pop_front()) }
}
impl Transport for &Mock {
  type Stream = Stream;
  async fn execute(&self, call: &Call) -> Result<Reply, Error> {
    self.calls.lock().unwrap().push(call.clone());
    Ok(self.replies.lock().unwrap().pop_front().expect("unexpected call"))
  }
  async fn execute_stream(&self, call: &Call) -> Result<Stream, Error> {
    let reply = self.execute(call).await?;
    let wire = format!("data: {}\n\n", String::from_utf8(reply.body).unwrap());
    Ok(Stream { chunks: wire.as_bytes().chunks(7).map(<[u8]>::to_vec).collect() })
  }
}
fn request(stream: bool) -> Request {
  serde_json::from_value(json!({
    "model": "gemini-test", "stream": stream,
    "conversation": [{"User": {"content": [{"Text": {"text": "hello"}}]}}],
    "tools": [{"name": "shell", "description": "Run a command", "input_schema": {
      "type": "object", "additionalProperties": false, "required": ["command"],
      "properties": {"command": {"type": "string"}, "default": {"type": "boolean", "default": false}}
    }}]
  })).unwrap()
}
fn credentials() -> Credentials {
  Credentials { api_key: "access".into(), project: Some("project-a".into()), refresh_token: Some("refresh+token".into()), ..Default::default() }
}
fn endpoint() -> Endpoint {
  Endpoint::new("https://cloud.example", "/v1internal:generateContent", AuthScheme::Bearer(None)).unwrap().with_session_id("session-a")
}
fn response() -> Value {
  json!({"response": {"candidates": [{"content": {"parts": [
    {"functionCall": {"name": "shell", "id": "call-a", "args": {"command": "pwd"}}, "thoughtSignature": "signature-a"}
  ]}, "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 2, "totalTokenCount": 12}}})
}
async fn calls() {
  for stream in [false, true] {
    let mock = Mock::default();
    mock.reply(response());
    let client = Client::new(ModelUseProtocol::GoogleAntigravityGenerateContent, endpoint(), &mock).with_credentials(credentials());
    let mut input = request(stream);
    let response = match client.call(&input).await.unwrap() {
      CallResponse::Complete(response) => *response,
      CallResponse::Stream(mut stream) => {
        let mut accumulator = stream.create_accumulator();
        while let Some(event) = stream.next().await.unwrap() { accumulator.feed(event).unwrap(); }
        accumulator.finish().unwrap()
      }
    };
    assert!(response.messages.iter().any(|message| matches!(message, Message::ToolUse { call_id, .. } if call_id == "call-a")));
    let first = mock.calls.lock().unwrap()[0].clone();
    assert_eq!(first.method, Method::Post);
    assert_eq!(first.url, if stream { "https://cloud.example/v1internal:streamGenerateContent?alt=sse" } else { "https://cloud.example/v1internal:generateContent" });
    assert!(first.headers.contains(&("authorization".into(), "Bearer access".into())));
    let body: Value = serde_json::from_slice(&first.body).unwrap();
    assert_eq!(body["project"], "project-a");
    assert_eq!(body["request"]["sessionId"], "session-a");
    assert_eq!(body["request"]["tools"][0]["functionDeclarations"][0]["parameters"]["type"], "OBJECT");
    assert_eq!(body["request"]["tools"][0]["functionDeclarations"][0]["parameters"]["properties"]["default"]["type"], "BOOLEAN");
    assert!(body["request"]["tools"][0]["functionDeclarations"][0]["parameters"].get("additionalProperties").is_none());
    input.conversation.extend(response.messages);
    input.conversation.push(serde_json::from_value(json!({"ToolResult": {"call_id": "call-a", "name": "shell", "content": [{"Text": {"text": "/tmp"}}], "is_error": false}})).unwrap());
    mock.reply(json!({"response": {"candidates": [{"content": {"parts": [{"text": "done"}]}, "finishReason": "STOP"}]}}));
    let _ = client.call(&input).await.unwrap();
    let second: Value = serde_json::from_slice(&mock.calls.lock().unwrap()[1].body).unwrap();
    let model = second["request"]["contents"].as_array().unwrap().iter().find(|turn| turn["role"] == "model").unwrap();
    assert_eq!(model["parts"][0]["thoughtSignature"], "signature-a");
  }
  for stream in [false, true] {
    let mock = Mock::default(); mock.reply(response());
    let consumer = Client::new(ModelUseProtocol::GoogleAntigravityGenerateContent, endpoint(), &mock).with_credentials(Credentials::from_api_key("access"));
    assert!(consumer.call(&request(stream)).await.is_ok());
    let call = mock.calls.lock().unwrap()[0].clone();
    assert!(serde_json::from_slice::<Value>(&call.body).unwrap().get("project").is_none());
    assert!(call.headers.contains(&("authorization".into(), "Bearer access".into())));
  }
  for stream in [false, true] {
    for body in [json!({"error": {"code": 403, "message": "denied"}}), json!({"unexpected": true})] {
      let mock = Mock::default(); mock.reply(body);
      let client = Client::new(ModelUseProtocol::GoogleAntigravityGenerateContent, endpoint(), &mock).with_credentials(credentials());
      assert!(client.call(&request(stream)).await.is_err());
    }
  }
}
async fn oauth_and_catalog() {
  let mock = Mock::default();
  mock.reply(json!({"access_token": "new-access", "expires_in": 3600}));
  let tokens = google_oauth::refresh(&&mock, &credentials()).await.unwrap();
  let renewed = credentials().renew(&tokens);
  assert_eq!(renewed.refresh_token.as_deref(), Some("refresh+token"));
  assert_eq!(renewed.project.as_deref(), Some("project-a"));
  assert_eq!(renewed.api_key, "new-access");
  let call = mock.calls.lock().unwrap()[0].clone();
  let form = reqwest::Url::parse(&format!("https://form.invalid/?{}", std::str::from_utf8(&call.body).unwrap())).unwrap();
  assert!(form.query_pairs().any(|(k,v)| k == "refresh_token" && v == "refresh+token"));
  assert_eq!(call.url, "https://oauth2.googleapis.com/token");
  assert!(call.headers.iter().all(|(name,_)| name != "authorization"));
  mock.reply(json!({"access_token": "no-expiry"}));
  assert!(google_oauth::refresh(&&mock, &credentials()).await.is_err());
  mock.reply(json!({"cloudaicompanionProject": {"id": "project-b"}}));
  assert_eq!(antigravity::project(&antigravity::load(&&mock, &credentials()).await.unwrap()).as_deref(), Some("project-b"));
  let load_call = mock.calls.lock().unwrap().last().unwrap().clone();
  assert_eq!(load_call.url, "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist");
  assert!(load_call.headers.iter().any(|(k, v)| k == "user-agent" && v == antigravity::USER_AGENT));
  assert!(load_call.headers.iter().all(|(k, _)| !matches!(k.as_str(), "x-client-name" | "x-client-version" | "x-machine-session-id")));
  mock.reply(json!({"models": {"claude-test": {"displayName": "Claude test"}}}));
  let page = model_list::fetch(&&mock, ModelListProtocol::GoogleAntigravityModels,
    &ModelListQuery::first("https://cloud.example", "/v1internal:fetchAvailableModels"), &[], &credentials(), 0).await.unwrap();
  assert_eq!(page.models[0].id, "claude-test");
  let call = mock.calls.lock().unwrap().last().unwrap().clone();
  assert_eq!(call.method, Method::Post);
  assert_eq!(serde_json::from_slice::<Value>(&call.body).unwrap(), json!({"project": "project-a"}));
  assert!(model_list::parse_page(ModelListProtocol::GoogleAntigravityModels, &json!({"models": []})).is_err());
}
fn main() {
  tokio::runtime::Builder::new_current_thread().enable_time().build().unwrap().block_on(async {
    imported_tool_history();
    claude_replay_thoughts();
    model_scoped_thoughts();
    empty_text_signatures().await;
    let private = "synthetic-private-marker";
    let c = Credentials { api_key:private.into(), refresh_token:Some(private.into()), ..Default::default() };
    let t = wish_core::protocol::endpoint::Tokens { access_token:private.into(), id_token:Some(private.into()), ..Default::default() };
    let call=Call {method:Method::Post,url:format!("https://example.invalid/{private}"),headers:vec![("authorization".into(),private.into())],body:private.into()};
    assert!(!format!("{c:?} {t:?} {call:?}").contains(private));
    native_recovery().await;
    calls().await;
    oauth_and_catalog().await;
    quota_and_extensions().await;
    grouped_models().await;
    tiered_models();
  });
  println!("Google subscription protocol checks passed");
}

async fn quota_and_extensions() {
  use wish_core::protocol::account_state::{self, AccountStateProtocol};
  use wish_core::protocol::model_use::request::google_antigravity;
  let body = json!({"groups":[{"displayName":"Gemini", "buckets":[
    {"bucketId":"weekly", "remainingFraction":0.25, "resetTime":"2026-11-05T00:00:00Z", "window":"weekly"},
    {"bucketId":"missing"}, {"bucketId":"empty", "remainingFraction":0}
  ]}]});
  let state = account_state::parse_account_body(AccountStateProtocol::GoogleAntigravityQuota, &body).unwrap();
  assert_eq!(state.quotas[0].used_percent.as_deref(), Some("75"));
  assert_eq!(state.quotas[0].resets_at.as_deref(), Some("2026-11-05T00:00:00Z"));
  assert!(state.quotas[1].used_percent.is_none());
  assert!(state.quotas[1].reached.is_none());
  assert_eq!(state.quotas[2].reached, Some(true));
  assert_eq!(state.warnings.len(), 1);
  assert!(account_state::parse_account_body(AccountStateProtocol::GoogleAntigravityQuota, &json!({})).is_err());
  let mock = Mock::default(); mock.reply(body);
  account_state::fetch(&&mock, AccountStateProtocol::GoogleAntigravityQuota, &credentials(), Some("https://cloud.example"), &[], 0).await.unwrap();
  let call = mock.calls.lock().unwrap()[0].clone();
  assert_eq!(call.method, Method::Post);
  assert!(call.url.ends_with(":retrieveUserQuotaSummary"));
  assert_eq!(serde_json::from_slice::<Value>(&call.body).unwrap()["project"], "project-a");
  for model in ["gemini-4-argon-high", "gemini-3.8-flash-high", "claude-sonnet-5-5-high"] {
    let mut req = request(false); req.model = model.into();
    req.reasoning = Some(serde_json::from_value(json!({"effort":"low", "enabled":false})).unwrap());
    let body = google_antigravity::render(&req).unwrap();
    assert_eq!(body["generationConfig"]["thinkingConfig"]["thinkingLevel"], "HIGH");
    assert!(body["generationConfig"]["thinkingConfig"].get("thinkingBudget").is_none());
  }
  use wish_core::extensions::google::search::CODEC;
  let query = wish_core::extensions::shared::web_search::SearchQuery { query: "Rust".into(), ..Default::default() };
  let draft = (CODEC.build)(&query, 0, &credentials()).unwrap();
  let wire:Value=serde_json::from_slice(&draft.body).unwrap();
  assert_eq!(wire["project"], "project-a");
  assert_eq!(wire["requestType"], "web_search");
  assert!(wire["request"]["tools"][0].get("googleSearch").is_some());
  let consumer = Credentials::from_api_key("access");
  let draft = (CODEC.build)(&query, 0, &consumer).unwrap();
  assert!(serde_json::from_slice::<Value>(&draft.body).unwrap().get("project").is_none());
  let grounded=json!({"response":{"candidates":[{"groundingMetadata":{
    "groundingChunks":[{"web":{"uri":"https://rust-lang.org", "title":"Rust"}}],
    "groundingSupports":[{"groundingChunkIndices":[0], "segment":{"text":"Rust documentation"}}]
  }}]}});
  let results=(CODEC.parse)(&grounded).unwrap();
  assert_eq!(results[0].url, "https://rust-lang.org");
  assert_eq!(results[0].snippet.as_deref(), Some("Rust documentation"));
  assert!((CODEC.parse)(&json!({"response":{"candidates":[{"content":{"parts":[{"text":"invented result"}]}}]}})).is_err());
  use wish_core::extensions::image_runtime::ImageDriver;
  let driver=&wish_core::extensions::google::antigravity_image_driver::DRIVER;
  let parameters=serde_json::from_value(json!({"responseModalities":["TEXT","IMAGE"]})).unwrap();
  let draft=driver.submission("gemini-3.1-flash-image", "a circle", &parameters).unwrap();
  let call=driver.call("https://cloud.example", "/v1internal:generateContent", &credentials(), draft).unwrap();
  let wire:Value=serde_json::from_slice(&call.body).unwrap();
  assert_eq!(wire["project"], "project-a");
  assert_eq!(wire["model"], "gemini-3.1-flash-image");
  assert_eq!(wire["requestType"], "image_gen");
  assert!(call.headers.iter().any(|(k,v)| k=="authorization" && v=="Bearer access"));
  assert!(driver.decode(&json!({"response":{"candidates":[{"content":{"parts":[{"inlineData":{"mimeType":"image/png","data":"eA=="}}]}}]}}), "", None).is_ok());
  assert!(driver.decode(&json!({"candidates":[]}), "", None).is_err());
  let draft = driver.submission("gemini-3.1-flash-image", "a circle", &parameters).unwrap();
  let call = driver.call("https://cloud.example", "/v1internal:generateContent", &consumer, draft).unwrap();
  assert!(serde_json::from_slice::<Value>(&call.body).unwrap().get("project").is_none());
  assert!(call.headers.iter().any(|(k, v)| k == "authorization" && v == "Bearer access"));
}

async fn grouped_models() {
  use wish_core::protocol::model_list::antigravity::{parse, resolve, normalize_overrides};
  let catalog=json!({"models":{
    "gemini-group-high":{"displayName":"Gemini Group (High)","maxTokens":1000,"maxOutputTokens":100},
    "gemini-group-medium":{"displayName":"Gemini Group (Medium)","maxTokens":2000,"maxOutputTokens":200},
    "gemini-group-low":{"displayName":"Gemini Group (Low)","maxTokens":3000,"maxOutputTokens":300},
    "gemini-group-tiered":{},
    "gemini-group-lite":{"supportsThinking":true},
    "gemini-group-image":{},
    "claude-group-thinking":{"supportsThinking":true},
    "gemini-base":{"supportsThinking":true},
    "gemini-base-thinking":{"supportsThinking":true},
    "gemini-toggle":{"supportsThinking":false},
    "gemini-toggle-thinking":{"supportsThinking":true},
    "gpt-oss-120b-medium":{},
    "tab_flash_lite_preview":{},"chat_123":{}
  }});
  let page=parse(&catalog).unwrap();
  assert_eq!(page.models.len(),7);
  let model=page.models.iter().find(|m| m.id=="gemini-group").unwrap();
  assert_eq!(model.name.as_deref(),Some("Gemini Group"));
  assert_eq!(model.reasoning_variants.len(),4);
  assert_eq!(model.default_reasoning_effort.as_deref(),Some("medium"));
  assert_eq!(model.context_window,Some(1000));
  assert_eq!(model.max_output_tokens,Some(100));
  assert!(page.models.iter().find(|m|m.id=="gemini-group-lite").unwrap().reasoning_variants.is_empty());
  assert!(page.models.iter().find(|m|m.id=="gemini-group-image").unwrap().reasoning_variants.is_empty());
  let mut req=request(false);req.model="gemini-group".into();
  assert_eq!(resolve(&req,&page.models).unwrap().model,"gemini-group-medium");
  for effort in ["low","medium","high","adaptive"] {
    req.reasoning=Some(serde_json::from_value(json!({"effort":effort})).unwrap());
    let expected=if effort=="adaptive" {"gemini-group-tiered".to_owned()} else {format!("gemini-group-{effort}")};
    assert_eq!(resolve(&req,&page.models).unwrap().model,expected);
  }
  for effort in ["max","none"] {
    req.reasoning=Some(serde_json::from_value(json!({"effort":effort})).unwrap());
    assert!(resolve(&req,&page.models).is_err());
  }
  req.model="gpt-oss-120b".into();req.reasoning=None;
  assert_eq!(resolve(&req,&page.models).unwrap().model,"gpt-oss-120b-medium");
  req.reasoning=Some(serde_json::from_value(json!({"effort":"low"})).unwrap());
  assert!(resolve(&req,&page.models).is_err());
  req.model="claude-group".into();req.reasoning=None;
  let thinking=resolve(&req,&page.models).unwrap();
  assert_eq!(thinking.model,"claude-group-thinking");
  assert!(wish_core::protocol::model_use::request::google_antigravity::render(&thinking).unwrap()["generationConfig"]["thinkingConfig"].get("thinkingBudget").is_some());
  req.model="gemini-base".into();req.reasoning=None;
  assert_eq!(resolve(&req,&page.models).unwrap().model,"gemini-base");
  req.reasoning=Some(serde_json::from_value(json!({"effort":"enabled"})).unwrap());
  assert_eq!(resolve(&req,&page.models).unwrap().model,"gemini-base-thinking");
  req.reasoning=Some(serde_json::from_value(json!({"effort":"default"})).unwrap());
  assert_eq!(resolve(&req,&page.models).unwrap().model,"gemini-base");
  req.model="gemini-toggle".into();req.reasoning=Some(serde_json::from_value(json!({"effort":"none"})).unwrap());
  let off=resolve(&req,&page.models).unwrap();
  assert_eq!(off.model,"gemini-toggle");
  assert_eq!(off.reasoning.unwrap().enabled,Some(false));
  let overrides=serde_json::from_value(json!({"gemini-group-low":{"context_window_tokens":500},"gemini-group-high":{"context_window_tokens":500,"reasoning_efforts":{"max":"max"}}})).unwrap();
  let normalized=normalize_overrides(&overrides);
  assert_eq!(normalized.len(),1);
  assert!(normalized["gemini-group"].get("reasoning_efforts").is_none());
  for stream in [false,true] {
    let mock=Mock::default();mock.reply(catalog.clone());mock.reply(response());
    let query=ModelListQuery::first("https://catalog.example", "/custom-models");
    let client=Client::new(ModelUseProtocol::GoogleAntigravityGenerateContent, endpoint(), &mock)
      .with_credentials(credentials()).with_model_list(ModelListProtocol::GoogleAntigravityModels)
      .with_model_list_source(query.clone());
    let mut req=request(stream);req.model="gemini-group".into();
    req.reasoning=Some(serde_json::from_value(json!({"effort":"low"})).unwrap());
    let _=client.call(&req).await.unwrap();
    let calls=mock.calls.lock().unwrap().clone();
    assert_eq!(calls.len(),2);
    assert_eq!(calls[0].url,"https://catalog.example/custom-models");
    let wire:Value=serde_json::from_slice(&calls[1].body).unwrap();
    assert_eq!(wire["model"],"gemini-group-low");
    assert_eq!(wire["request"]["thinkingLevel"],Value::Null);
    assert_eq!(wire["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"],"LOW");
    let _=client.clone().get_model_list(&query).await.unwrap();
    assert_eq!(mock.calls.lock().unwrap().len(),2,"picker and cloned clients share the catalog");
    req.reasoning=Some(serde_json::from_value(json!({"effort":"max"})).unwrap());
    assert!(client.call(&req).await.is_err());
    assert_eq!(mock.calls.lock().unwrap().len(),2,"unsupported effort sends no generation");
    mock.reply(response());req.model="gemini-group-high".into();req.reasoning=None;
    let _=client.call(&req).await.unwrap();
    let wire:Value=serde_json::from_slice(&mock.calls.lock().unwrap().last().unwrap().body).unwrap();
    assert_eq!(wire["model"],"gemini-group-high");
  }
}

struct RecoveryMock {
  calls: Mutex<Vec<Call>>,
  streams: Mutex<VecDeque<VecDeque<Result<Vec<u8>, Error>>>>,
}
struct RecoveryStream { chunks: VecDeque<Result<Vec<u8>, Error>> }
impl ReplyStream for RecoveryStream {
  fn get_status(&self) -> u16 { 200 }
  fn get_retry_after_ms(&self) -> Option<u64> { None }
  fn get_headers(&self) -> &[(String,String)] { &[] }
  fn get_limits(&self) -> Limits { Limits::default() }
  async fn next(&mut self) -> Result<Option<Vec<u8>>,Error> { self.chunks.pop_front().transpose() }
}
impl Transport for &RecoveryMock {
  type Stream = RecoveryStream;
  async fn execute(&self, _: &Call) -> Result<Reply,Error> { panic!("buffered request") }
  async fn execute_stream(&self, call: &Call) -> Result<RecoveryStream,Error> {
    self.calls.lock().unwrap().push(call.clone());
    Ok(RecoveryStream { chunks:self.streams.lock().unwrap().pop_front().expect("unexpected replay") })
  }
}
fn chunk(parts: Value, token: Option<&str>, finish: Option<&str>, output: u64) -> Result<Vec<u8>, Error> {
  let mut candidate=json!({"content":{"parts":parts}});
  if let Some(token)=token {candidate["continuationToken"]=json!(token);}
  if let Some(finish)=finish {candidate["finishReason"]=json!(finish);}
  Ok(format!("data: {}\n\n",json!({"response":{"candidates":[candidate],"usageMetadata":{
    "promptTokenCount":10,"candidatesTokenCount":output,"totalTokenCount":10+output}}})).into_bytes())
}
fn disconnect() -> Result<Vec<u8>, Error> {
  Err(Error::Transport(wish_core::protocol::error::TransportFailure { retryable:false,message:"fixture dropped stream".into() }))
}
async fn native_recovery() {
  use wish_core::protocol::StreamEvent;
  use wish_core::utils::retry::RetryPolicy;
  let no_wait=RetryPolicy { max_attempts:3,delay_ms:0,jitter_ms:0,linear:false };
  for mode in [0,1,2] {
    let dropped = mode != 0;
    let mut first=VecDeque::from([
      chunk(json!([{"thought":true,"text":"summary"}]),None,None,1),
      chunk(json!([{"text":"kept "}]),Some("private-checkpoint"),if dropped {None} else {Some("CONTINUATION")},2),
    ]);
    if dropped {
      first.push_back(chunk(json!([{"text":"discarded"},{"functionCall":{"name":"shell","args":{"command":"must never run"}}}]),None,None,9));
      if mode == 1 { first.push_back(disconnect()); }
    }
    let mock=RecoveryMock { calls:Mutex::new(vec![]),streams:Mutex::new(VecDeque::from([first,VecDeque::from([
      chunk(json!([{"text":"done"}]),None,Some("STOP"),3)
    ])])) };
    let client=Client::new(ModelUseProtocol::GoogleAntigravityGenerateContent,endpoint(),&mock)
      .with_credentials(credentials()).with_retry_policies(no_wait,no_wait);
    let CallResponse::Stream(mut stream)=client.call(&request(true)).await.unwrap() else {panic!()};
    let mut accumulator=stream.create_accumulator();let mut events=vec![];
    while let Some(event)=stream.next().await.unwrap() {events.push(event.clone());accumulator.feed(event).unwrap();}
    assert_eq!(events.iter().filter(|event| matches!(event, StreamEvent::InputTokens { .. })).count(), 1, "one initial input observation per logical call");
    let response=accumulator.finish().unwrap();
    let text=serde_json::to_string(&response.messages).unwrap();
    assert!(text.contains("kept done"),"{text}");assert!(!text.contains("discarded"));assert!(!text.contains("must never run"));
    assert_eq!(response.usage.input_tokens,Some(20));assert_eq!(response.usage.output_tokens,Some(5));
    assert!(events.iter().any(|e| matches!(e,StreamEvent::Rewind{..})));
    assert!(!serde_json::to_string(&events).unwrap().contains("private-checkpoint"));
    let calls=mock.calls.lock().unwrap();assert_eq!(calls.len(),2);
    let mut resumed:Value=serde_json::from_slice(&calls[1].body).unwrap();
    assert_eq!(resumed["request"].as_object_mut().unwrap().remove("continuationToken"),Some(json!("private-checkpoint")));
    assert_eq!(resumed,serde_json::from_slice::<Value>(&calls[0].body).unwrap());
    assert_eq!(calls[0].headers,calls[1].headers);
  }
  // No token means no native retry, even though an ordinary network retry might be useful.
  for terminal in [false,true] {
    let mock=RecoveryMock {calls:Mutex::new(vec![]),streams:Mutex::new(VecDeque::from([VecDeque::from([
      chunk(json!([{"text":"partial"}]),None,if terminal {Some("CONTINUATION")} else {None},1),disconnect()
    ])]))};
    let client=Client::new(ModelUseProtocol::GoogleAntigravityGenerateContent,endpoint(),&mock).with_credentials(credentials()).with_retry_policies(no_wait,no_wait);
    match client.call(&request(true)).await {
      Ok(CallResponse::Stream(mut stream)) => { while let Ok(Some(_))=stream.next().await {} },
      Err(_) => {}, _ => panic!(),
    }
    assert_eq!(mock.calls.lock().unwrap().len(),1);
  }
  // Stop while sleeping: dropping the stream never submits the recovery request.
  let mock=RecoveryMock {calls:Mutex::new(vec![]),streams:Mutex::new(VecDeque::from([VecDeque::from([
    chunk(json!([{"text":"prefix"}]),Some("cancel-checkpoint"),None,1),disconnect()
  ])]))};
  let client=Client::new(ModelUseProtocol::GoogleAntigravityGenerateContent,endpoint(),&mock).with_credentials(credentials());
  let CallResponse::Stream(mut stream)=client.call(&request(true)).await.unwrap() else {panic!()};
  while !matches!(stream.next().await.unwrap(),Some(StreamEvent::Recovering{..})) {}
  let _=stream.next().await.unwrap(); // committed usage
  assert!(tokio::time::timeout(std::time::Duration::from_millis(10),stream.next()).await.is_err());
  // Cancelling just one pending next() must neither reset its deadline nor submit a new POST.
  assert!(tokio::time::timeout(std::time::Duration::from_millis(10),stream.next()).await.is_err());
  stream.abort();assert_eq!(mock.calls.lock().unwrap().len(),1);
  // Interrupt a resume *after* submission but before it returns any headers. A second poll
  // must fail closed instead of panicking, ending as a normal reply, or submitting again.
  struct Paused { calls: std::sync::atomic::AtomicUsize }
  impl Transport for &Paused {
    type Stream = RecoveryStream;
    async fn execute(&self, _: &Call) -> Result<Reply, Error> { unreachable!() }
    async fn execute_stream(&self, _: &Call) -> Result<RecoveryStream, Error> {
      match self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst) {
        0 => Ok(RecoveryStream {chunks: VecDeque::from([chunk(json!([{"text":"prefix"}]),Some("checkpoint"),Some("CONTINUATION"),1)])}),
        1 => std::future::pending().await,
        _ => panic!("resubmit after an abandoned resume"),
      }
    }
  }
  let mock=Paused {calls:0.into()};
  let client=Client::new(ModelUseProtocol::GoogleAntigravityGenerateContent,endpoint(),&mock).with_credentials(credentials()).with_retry_policies(no_wait,no_wait);
  let CallResponse::Stream(mut stream)=client.call(&request(true)).await.unwrap() else {panic!()};
  while !matches!(stream.next().await.unwrap(), Some(StreamEvent::Recovering{..})) {}
  let _=stream.next().await.unwrap();
  assert!(tokio::time::timeout(std::time::Duration::from_millis(30), stream.next()).await.is_err());
  assert_eq!(mock.calls.load(std::sync::atomic::Ordering::SeqCst),2);
  assert!(matches!(stream.next().await, Err(Error::Transport(failure)) if !failure.retryable));
  assert!(stream.next().await.unwrap().is_none());

}

// Switching from Responses to Gemini preserves the completed calls and their results.
fn imported_tool_history() {
  use wish_core::protocol::model_use::request::{google_generate_content, google_antigravity};
  let mut input = request(false);
  input.conversation.extend(serde_json::from_value::<Vec<Message>>(json!([
    {"Reasoning":{"plaintext":"imported summary", "display":"", "signature":"foreign-proof", "ciphertext":"encrypted", "opaque_kind":"OpenAiEncrypted"}},
    {"ToolUse":{"call_id":"a", "name":"shell", "arguments":{"command":"first"}}},
    {"ToolUse":{"call_id":"b", "name":"shell", "arguments":{"command":"second"}}},
    {"ToolResult":{"call_id":"a", "name":"shell", "content":{"result":"first result"}}},
    {"ToolResult":{"call_id":"b", "name":"shell", "content":{"result":"second result"}}},
    {"Reasoning":{"plaintext":"", "display":"", "signature":"native-google-proof", "ciphertext":"", "opaque_kind":"GoogleSignature"}},
    {"ToolUse":{"call_id":"c", "name":"shell", "arguments":{"command":"third"}}},
    {"ToolUse":{"call_id":"d", "name":"shell", "arguments":{"command":"fourth"}}},
    {"ToolResult":{"call_id":"c", "name":"shell", "content":{"result":"third result"}}},
    {"ToolResult":{"call_id":"d", "name":"shell", "content":{"result":"fourth result"}}}
  ])).unwrap());
  for model in ["gemini-3.8-flash", "gemini-4-argon-high", "publishers/google/models/gemini-3-pro", "gemini-2.5-pro", "claude-sonnet-thinking"] {
    input.model = model.into();
    let original = serde_json::to_value(&input).unwrap();
    let body = google_generate_content::render(&input).unwrap();
    let parts = body["contents"][1]["parts"].as_array().unwrap();
    let calls: Vec<_> = parts.iter().filter(|part| part.get("functionCall").is_some()).collect();
    if model.contains("gemini-3") || model.contains("gemini-4") {
      assert_eq!(calls[0]["thoughtSignature"], "skip_thought_signature_validator");
    } else {
      assert!(calls[0].get("thoughtSignature").is_none());
    }
    assert!(calls[1].get("thoughtSignature").is_none());
    assert_eq!(calls[0]["functionCall"]["id"], "a");
    assert_eq!(body["contents"][2]["parts"][0]["functionResponse"]["id"], "a");
    assert_eq!(body["contents"][2]["parts"][1]["functionResponse"]["id"], "b");
    assert_eq!(body["contents"][3]["parts"][0]["thoughtSignature"], "native-google-proof");
    assert!(body["contents"][3]["parts"][1].get("thoughtSignature").is_none());
    assert!(!body.to_string().contains("foreign-proof"));
    assert_eq!(serde_json::to_value(&input).unwrap(), original);
    if model == "gemini-3.8-flash" {
      let wrapped = google_antigravity::render(&input).unwrap();
      assert_eq!(wrapped["contents"], body["contents"]);
    }
  }
}

fn claude_replay_thoughts() {
  use wish_core::protocol::model_use::request::{google_generate_content, google_antigravity};
  let mut input = request(false);
  input.model = "claude-opus-5-5".into();
  input.conversation.extend(serde_json::from_value::<Vec<Message>>(json!([
    {"Reasoning":{"plaintext":"unsigned Gemini summary", "display":"summary", "signature":"", "ciphertext":""}},
    {"Reasoning":{"plaintext":"foreign signed summary", "display":"", "signature":"foreign-proof", "ciphertext":"", "opaque_kind":"AnthropicSignature"}},
    {"Reasoning":{"plaintext":"untyped legacy summary", "display":"", "signature":"unknown-proof", "ciphertext":""}},
    {"Reasoning":{"plaintext":"", "display":"", "signature":"native-answer-proof", "ciphertext":"", "opaque_kind":"GoogleSignature"}},
    {"Assistant":{"content":[{"Text":{"text":"Imported answer"}}]}},
    {"User":{"content":[{"Text":{"text":"Continue"}}]}},
    {"Reasoning":{"plaintext":"native thought", "display":"display is not replayed", "signature":"native-thought-proof", "ciphertext":"", "opaque_kind":"GoogleSignature"}},
    {"Reasoning":{"plaintext":"", "display":"", "signature":"native-call-proof", "ciphertext":"", "opaque_kind":"GoogleSignature"}},
    {"ToolUse":{"call_id":"a", "name":"shell", "arguments":{"command":"first"}}},
    {"ToolResult":{"call_id":"a", "name":"shell", "content":{"result":"first result"}}},
    {"Reasoning":{"plaintext":"interrupted thinking", "display":"", "signature":"", "ciphertext":"", "opaque_kind":"GoogleSignature"}},
    {"Assistant":{"content":[{"Text":{"text":"Done"}}]}},
    {"User":{"content":[{"Text":{"text":"Next"}}]}}
  ])).unwrap());
  let original = serde_json::to_value(&input).unwrap();
  let body = google_antigravity::render(&input).unwrap();
  assert_eq!(body["contents"][1]["parts"], json!([
    {"text":"Imported answer", "thoughtSignature":"native-answer-proof"}
  ]));
  assert_eq!(body["contents"][3]["parts"], json!([
    {"thought":true, "text":"native thought", "thoughtSignature":"native-thought-proof"},
    {"functionCall":{"name":"shell", "id":"a", "args":{"command":"first"}}, "thoughtSignature":"native-call-proof"}
  ]));
  assert_eq!(body["contents"][4]["parts"][0]["functionResponse"]["id"], "a");
  assert_eq!(body["contents"][5]["parts"], json!([{"text":"Done"}]));
  assert!(!body.to_string().contains("skip_thought_signature_validator"));
  assert_eq!(serde_json::to_value(&input).unwrap(), original, "only project the outgoing request");

  // Gemini still accepts its unsigned summaries and keeps its own renderer unchanged.
  input.model = "gemini-3-pro".into();
  let gemini = google_generate_content::render(&input).unwrap();
  assert!(gemini.to_string().contains("unsigned Gemini summary"));
  assert_eq!(google_antigravity::render(&input).unwrap()["contents"], gemini["contents"]);

  // An interrupted reasoning-only turn must not leave empty or adjacent same-role turns.
  input = request(false);
  input.model = "claude-test-thinking".into();
  input.conversation.extend(serde_json::from_value::<Vec<Message>>(json!([
    {"Reasoning":{"plaintext":"interrupted", "display":"", "signature":"", "ciphertext":""}},
    {"User":{"content":[{"Text":{"text":"Try again"}}]}}
  ])).unwrap());
  let body = google_antigravity::render(&input).unwrap();
  assert_eq!(body["contents"], json!([{"role":"user","parts":[{"text":"hello"},{"text":"Try again"}]}]));
}

fn model_scoped_thoughts() {
  use wish_core::protocol::model_use::request::{google_generate_content, google_antigravity};
  let models = ["gemini-4-test", "gemini-3-test", "claude-test", "gpt-oss-120b"];
  let mut input = request(false);
  for (i, model) in models.iter().enumerate() {
    input.conversation.extend(serde_json::from_value::<Vec<Message>>(json!([
      {"Reasoning":{"source_model":model,"opaque_kind":"GoogleSignature","plaintext":"native thought","display":"display", "signature":format!("{model}:thought"),"ciphertext":""}},
      {"Reasoning":{"source_model":model,"opaque_kind":"GoogleSignature","plaintext":"","display":"", "signature":format!("{model}:answer"),"ciphertext":""}},
      {"Assistant":{"content":[{"Text":{"text":format!("answer {i}")}}]}},
      {"Reasoning":{"source_model":model,"opaque_kind":"GoogleSignature","plaintext":"","display":"", "signature":format!("{model}:tool"),"ciphertext":""}},
      {"ToolUse":{"call_id":format!("a{i}"),"name":"shell","arguments":{"command":"first"}}},
      {"ToolUse":{"call_id":format!("b{i}"),"name":"shell","arguments":{"command":"parallel"}}},
      {"ToolResult":{"call_id":format!("a{i}"),"name":"shell","content":{"result":"first result"}}},
      {"ToolResult":{"call_id":format!("b{i}"),"name":"shell","content":{"result":"parallel result"}}},
      {"User":{"content":[{"Text":{"text":"Next"}}]}}
    ])).unwrap());
  }
  for model in models {
    for target in [model.to_string(), format!("{model}-high"), format!("{model}-tiered-high"), format!("projects/p/locations/l/publishers/google/models/{model}")] {
      input.model = target;
      let original = serde_json::to_value(&input).unwrap();
      for body in [google_generate_content::render(&input).unwrap(), google_antigravity::render(&input).unwrap()] {
        let parts: Vec<&Value> = body["contents"].as_array().unwrap().iter()
          .flat_map(|turn| turn["parts"].as_array().unwrap()).collect();
        assert_eq!(parts.iter().filter(|p| p["thought"] == true).count(), 1);
        assert_eq!(parts.iter().filter(|p| p.get("functionCall").is_some()).count(), 8);
        assert_eq!(parts.iter().filter(|p| p.get("functionResponse").is_some()).count(), 8);
        for (i, source) in models.iter().enumerate() {
          let answer = parts.iter().find(|p| p["text"] == format!("answer {i}")).unwrap();
          let call = parts.iter().find(|p| p["functionCall"]["id"] == format!("a{i}")).unwrap();
          let parallel = parts.iter().find(|p| p["functionCall"]["id"] == format!("b{i}")).unwrap();
          assert!(parallel.get("thoughtSignature").is_none());
          if *source == model {
            assert_eq!(answer["thoughtSignature"], format!("{model}:answer"));
            assert_eq!(call["thoughtSignature"], format!("{model}:tool"));
          } else {
            assert!(answer.get("thoughtSignature").is_none());
            if model.starts_with("gemini-") {
              assert_eq!(call["thoughtSignature"], "skip_thought_signature_validator");
            } else {
              assert!(call.get("thoughtSignature").is_none());
            }
          }
        }
        assert!(!body.to_string().contains("source_model"));
      }
      assert_eq!(serde_json::to_value(&input).unwrap(), original);
    }
  }
}

fn tiered_models() {
  use wish_core::protocol::model_list::antigravity::{parse, resolve, normalize_overrides, variant};
  let page = parse(&json!({"models":{
    "gemini-hydrogen-high":{"displayName":"Gemini Hydrogen (High)"},
    "gemini-hydrogen-tiered-high":{"displayName":"Gemini Hydrogen (High)"},
    "gemini-hydrogen-xhigh":{"displayName":"Gemini Hydrogen (XHigh)"},
    "gemini-hydrogen-tiered-xhigh":{"displayName":"Gemini Hydrogen (XHigh)"},
    "gemini-hydrogen-low":{"disabled":true},
    "gemini-only-tiered-high":{"displayName":"Gemini Only (High)"},
    "gemini-carbon-disabled":{"displayName":"Gemini Carbon"},
    "gemini-unavailable":{"disabled":true},
    "gemini-available":{"disabled":false},
    "gemini-empty-quota":{"quotaInfo":{"remainingFraction":0}}
  }})).unwrap();
  assert_eq!(page.models.iter().map(|m|m.id.as_str()).collect::<Vec<_>>(),
    vec!["gemini-available", "gemini-empty-quota", "gemini-hydrogen", "gemini-only"]);
  let model = page.models.iter().find(|m|m.id == "gemini-hydrogen").unwrap();
  assert_eq!(model.name.as_deref(), Some("Gemini Hydrogen"));
  assert_eq!(model.reasoning_variants.len(), 2);
  assert_eq!(model.reasoning_variants["high"], "gemini-hydrogen-high");
  assert_eq!(model.reasoning_variants["xhigh"], "gemini-hydrogen-xhigh");
  assert_eq!(variant("gemini-hydrogen-tiered-xhigh"), Some(("gemini-hydrogen", "xhigh")));
  assert_eq!(wish_core::protocol::model_list::public_model_id("google_antigravity_generate_content", "gemini-hydrogen-tiered-high"), "gemini-hydrogen");
  let mut input = request(false);
  input.model = "gemini-only".into();
  assert_eq!(resolve(&input, &page.models).unwrap().model, "gemini-only-tiered-high");
  input.model = "gemini-hydrogen-tiered-xhigh".into();
  assert_eq!(resolve(&input, &page.models).unwrap().model, input.model, "explicit historical routes stay unchanged");
  let overrides = serde_json::from_value(json!({
    "gemini-hydrogen-tiered-high":{"context_window_tokens":1000},
    "gemini-carbon-disabled":{}, "gemini-unavailable":{"disabled":true}
  })).unwrap();
  let normalized = normalize_overrides(&overrides);
  assert_eq!(normalized.len(), 1);
  assert_eq!(normalized["gemini-hydrogen"]["default_reasoning_effort"], "high");
}

async fn empty_text_signatures() {
  use wish_core::protocol::model_use::request::google_antigravity;
  for stream in [false, true] {
    for more_text in [false, true] {
      let mock = Mock::default();
      let mut parts = vec![json!({"text":"Answer"}), json!({"text":"", "thoughtSignature":"empty-part-proof"})];
      if more_text { parts.push(json!({"text":"After"})); }
      mock.reply(json!({"response":{"candidates":[{"content":{"role":"model","parts":parts},"finishReason":"STOP"}]}}));
      let client = Client::new(ModelUseProtocol::GoogleAntigravityGenerateContent, endpoint(), &mock).with_credentials(credentials());
      let mut input = request(stream);
      input.model = "gemini-4-test".into();
      let response = match client.call(&input).await.unwrap() {
        CallResponse::Complete(response) => *response,
        CallResponse::Stream(mut stream) => {
          let mut accumulator = stream.create_accumulator();
          while let Some(event) = stream.next().await.unwrap() { accumulator.feed(event).unwrap(); }
          accumulator.finish().unwrap()
        }
      };
      input.conversation.extend(response.messages);
      for message in &mut input.conversation {
        if let Message::Reasoning { source_model, .. } = message { *source_model = Some("gemini-4-test".into()); }
      }
      input.conversation.push(serde_json::from_value(json!({"User":{"content":[{"Text":{"text":"Continue"}}]}})).unwrap());
      let body = google_antigravity::render(&input).unwrap();
      assert_eq!(body["contents"][1]["parts"], json!(parts), "signed empty text stays in its original part (stream={stream})");
      for model in ["claude-test", "gpt-oss-120b", "gemini-3-test"] {
        input.model = model.into();
        let body = google_antigravity::render(&input).unwrap();
        assert!(!body.to_string().contains("empty-part-proof"));
        assert_eq!(body["contents"][1]["parts"][0]["text"], "Answer");
      }
    }
  }

  // Older stream decoders kept the proof but omitted its empty text block.
  let mut input = request(false);
  input.model = "gemini-4-test".into();
  input.conversation.extend(serde_json::from_value::<Vec<Message>>(json!([
    {"Assistant":{"content":[{"Text":{"text":"Legacy answer"}}]}},
    {"Reasoning":{"source_model":"gemini-4-test","opaque_kind":"GoogleSignature","plaintext":"","display":"","signature":"legacy-tail-proof","ciphertext":""}},
    {"User":{"content":[{"Text":{"text":"Continue"}}]}}
  ])).unwrap());
  let original = serde_json::to_value(&input).unwrap();
  let body = google_antigravity::render(&input).unwrap();
  assert_eq!(body["contents"][1]["parts"], json!([
    {"text":"Legacy answer"}, {"text":"","thoughtSignature":"legacy-tail-proof"}
  ]));
  assert_eq!(serde_json::to_value(&input).unwrap(), original);
}
