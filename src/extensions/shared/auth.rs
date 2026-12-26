//! Shared authentication for extensions with the same wire contract.
use crate::protocol::{
  attempt::Call,
  endpoint::{AuthScheme, Credentials, Draft, Endpoint},
  error::Error,
};
use crate::utils::time::unix_seconds;

pub(crate) fn bearer_ready(credentials: &Credentials) -> bool {
  !credentials.api_key.is_empty()
}

pub(crate) fn bearer_call(
  base: &str,
  path: &str,
  credentials: &Credentials,
  draft: Draft,
) -> Result<Call, Error> {
  let endpoint = Endpoint::new(base, path, AuthScheme::Bearer(None))?;
  endpoint.build_call(draft, credentials, unix_seconds())
}
