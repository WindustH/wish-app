//! Shared URL validation for service endpoints and artifact transfers.
use crate::protocol::{
  endpoint::{AuthScheme, Endpoint},
  error::Error,
};
pub fn validate_url(url: &str) -> Result<reqwest::Url, Error> {
  let parsed = reqwest::Url::parse(url).map_err(|_| Error::Build("invalid service URL".into()))?;
  if !matches!(parsed.scheme(), "https" | "http")
    || parsed.host_str().is_none()
    || !parsed.username().is_empty()
    || parsed.password().is_some()
  {
    return Err(Error::Build("URL must be HTTP(S) without credentials".into()));
  }
  Ok(parsed)
}
/// Service bases use Endpoint's stricter contract; artifact URLs may carry signed queries.
pub fn validate_base_url(url: &str) -> Result<(), Error> {
  Endpoint::new(url, "/", AuthScheme::None).map(|_| ())
}
