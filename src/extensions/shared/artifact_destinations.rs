//! Artifact URLs are untrusted provider output. Only the explicitly configured service
//! origin may use a local address; other destinations require public HTTPS. The configured
//! proxy remains a trusted network hop and is responsible for its own DNS/egress policy.
pub(super) use crate::utils::public_ip as public;
use std::net::IpAddr;
pub(super) fn trusted(url: &reqwest::Url, base: &str) -> bool {
  super::urls::validate_url(base).is_ok_and(|base| base.origin() == url.origin())
}
pub(super) fn validate(value: &str, base: &str) -> Result<reqwest::Url, String> {
  let url = super::urls::validate_url(value).map_err(|e| e.to_string())?;
  if value.len() > 8192 || url.fragment().is_some() {
    return Err("invalid artifact URL".into());
  }
  if trusted(&url, base) {
    return Ok(url);
  }
  let hostname = url.host_str().unwrap_or_default().trim_end_matches('.').to_ascii_lowercase();
  if url.scheme() != "https"
    || hostname == "localhost"
    || hostname.ends_with(".localhost")
    || hostname.ends_with(".local")
    || hostname.trim_matches(['[', ']']).parse::<IpAddr>().is_ok_and(|ip| !public(ip))
  {
    return Err("artifact URL must use public HTTPS or the configured service origin".into());
  }
  Ok(url)
}
#[derive(Default)]
pub(super) struct PublicDns;
impl reqwest::dns::Resolve for PublicDns {
  fn resolve(&self, name: reqwest::dns::Name) -> reqwest::dns::Resolving {
    Box::pin(async move {
      let addresses: Vec<_> = tokio::net::lookup_host((name.as_str(), 0)).await?.collect();
      if addresses.is_empty() || addresses.iter().any(|address| !public(address.ip())) {
        return Err(
          std::io::Error::other("artifact hostname resolves to a non-public address").into(),
        );
      }
      Ok(Box::new(addresses.into_iter()) as reqwest::dns::Addrs)
    })
  }
}
