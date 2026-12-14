// Offline vectors from AWS CRT (aws-c-auth 1.0.0, header signing, normalized path,
// double URI encoding, no checksum header). The regular UTF-8 cases also match
// @smithy/signature-v4 5.6.12 with uriEscapePath=true and applyChecksum=false.
use wish_core::protocol::{
  endpoint::{AuthScheme, Credentials, Draft, Endpoint},
  error::Error,
};

const NOW: u64 = 1_735_689_599;
const DATE: &str = "20241231T235959Z";
const BODY: &[u8] = br#"{"messages":[]}"#;

fn assert_signature(
  call: &wish_core::protocol::attempt::Call,
  signature: &str,
  token: Option<&str>,
) {
  let header = |name| call.headers.iter().find(|(k, _)| k == name).map(|(_, v)| v.as_str());
  let token_header = if token.is_some() { ";x-amz-security-token" } else { "" };
  let authorization = format!(
    "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20241231/us-east-1/bedrock/aws4_request, SignedHeaders=host;x-amz-date{token_header}, Signature={signature}"
  );
  assert_eq!(header("x-amz-date"), Some(DATE));
  assert_eq!(header("authorization"), Some(authorization.as_str()));
  assert_eq!(header("x-amz-security-token"), token);
}

fn main() {
  let mut credentials = Credentials {
    region: Some("us-east-1".into()),
    access_key_id: Some("AKIDEXAMPLE".into()),
    secret_access_key: Some("wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY".into()),
    expires_at: Some(NOW + 1),
    ..Credentials::default()
  };
  let endpoint = Endpoint::new(
    "https://BEDROCK-runtime.us-east-1.amazonaws.com:443",
    "/model/{model}/converse",
    AuthScheme::SigV4,
  )
  .unwrap();
  let path = endpoint.resolve_path("anthropic.claude-3-5-sonnet-20241022-v2:0");
  let draft = Draft::post(Some(path), Vec::new(), BODY.to_vec());
  let call = endpoint.build_call(draft.clone(), &credentials, NOW).unwrap();
  assert_eq!(
    call.url,
    "https://BEDROCK-runtime.us-east-1.amazonaws.com:443/model/anthropic.claude-3-5-sonnet-20241022-v2%3A0/converse"
  );
  assert_signature(&call, "a01f540b89ed6488ecd06cf73bd2cc0d281e5efb3ac92cda7a03f641ca67da2b", None);
  assert!(
    matches!(endpoint.build_call(draft, &credentials, NOW + 1), Err(Error::Renewal { expires_at }) if expires_at == NOW + 1)
  );

  credentials.session_token = Some("test+/=".into());
  let endpoint = Endpoint::new(
    "https://bedrock-runtime.us-east-1.amazonaws.com",
    "/model/{model}/converse-stream",
    AuthScheme::SigV4,
  )
  .unwrap();
  let path = endpoint.resolve_path("arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-3-5-sonnet-20241022-v2:0");
  let call = endpoint
    .build_call(Draft::post(Some(path), Vec::new(), BODY.to_vec()), &credentials, NOW)
    .unwrap();
  assert!(call.url.contains("inference-profile%2Fus.anthropic"));
  assert_signature(
    &call,
    "8a3ecdfc6767609089b75f17e163af0cfaf96317f3aa08fd25f65ed2f4687532",
    Some("test+/="),
  );

  credentials.session_token = None;
  let endpoint = Endpoint::new(
    "http://BEDROCK.us-east-1.amazonaws.com:80",
    "/foundation-models",
    AuthScheme::SigV4,
  )
  .unwrap();
  let draft = Draft::get(vec![
    ("byOutputModality".into(), "TEXT".into()),
    ("byProvider".into(), "Anthropic".into()),
  ]);
  let call = endpoint.build_call(draft, &credentials, NOW).unwrap();
  assert!(call.url.ends_with("?byOutputModality=TEXT&byProvider=Anthropic"));
  assert_signature(&call, "f7480cb10fe15d4f550becf012da4f903b977c78dc703a633a1fb803bf78e872", None);

  // AWS CRT treats a literal '+' as a plus, not a form-encoded space; it also
  // preserves percent-encoded bytes that are not UTF-8 (the %ff variant).
  for (value, signature) in [
    ("%c3%bc", "1cfd1dea5a79c6bcb48455481c9b46effd28a830e96584d1ddbbed2d1bb928df"),
    ("%ff", "e7ef003ca0252a15e6f78ac224556bbbd57dd34220dff432c26b7c11171c2804"),
  ] {
    let path = format!(
      "/prefix//discard/../foundation-models/?z=last&x=%2f&x=%20&x=+&empty=&raw=~&%C3%A9={value}"
    );
    let endpoint =
      Endpoint::new("https://BEDROCK.us-east-1.amazonaws.com:8443", &path, AuthScheme::SigV4)
        .unwrap();
    let call = endpoint.build_call(Draft::get(Vec::new()), &credentials, NOW).unwrap();
    assert!(call.url.ends_with(&path));
    assert_signature(&call, signature, None);
  }
  let endpoint =
    Endpoint::new("https://bedrock.us-east-1.amazonaws.com", "/?x=%", AuthScheme::SigV4).unwrap();
  assert!(matches!(
    endpoint.build_call(Draft::get(Vec::new()), &credentials, NOW),
    Err(Error::Build(_))
  ));
}
