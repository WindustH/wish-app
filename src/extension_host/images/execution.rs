//! One paid submission. Only an explicit supplier rejection can clear uncertainty.
use super::{ImageProtocol, ImageReply};
use crate::{
  protocol::attempt::{Call, Transport},
  transport::ReqwestTransport,
};
use std::sync::atomic::{AtomicBool, Ordering};

pub(crate) async fn run(
  protocol: ImageProtocol,
  transport: &ReqwestTransport,
  call: Call,
  submitted: &AtomicBool,
) -> Result<ImageReply, String> {
  submitted.store(true, Ordering::Relaxed);
  let reply = transport.execute(&call).await.map_err(|_| "Image request interrupted; upstream outcome may be unknown. Do not automatically submit it again.".to_string())?;
  if !reply.is_success()
    && let Some(reason) = protocol.0.rejection(reply.status, &reply.body)
  {
    submitted.store(false, Ordering::Relaxed);
    return Err(reason);
  }
  let body = crate::protocol::http_error::read_provider_json(reply, "image_generation")
    .map_err(|e| e.to_string())?;
  protocol.0.decode(&body).map_err(|e| e.to_string())
}
