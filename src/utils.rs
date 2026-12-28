//! Shared mechanisms without protocol, session or execution policy dependencies.
pub use wish_core::utils::{blocking, control, resource_id, retry, time};
pub mod atomic_file;
pub mod bounded_file;
pub mod token;

pub mod image_format;
pub mod media_format;

pub mod keyed_lock;
pub mod model_image;

pub mod memory;

/// Adapt a streaming SHA-256 digest to serializers and `io::copy` without buffering the input.
pub(crate) struct DigestWriter<'a>(pub(crate) &'a mut sha2::Sha256);
impl std::io::Write for DigestWriter<'_> {
  fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
    sha2::Digest::update(self.0, bytes);
    Ok(bytes.len())
  }
  fn flush(&mut self) -> std::io::Result<()> {
    Ok(())
  }
}

mod public_ip;
pub(crate) use public_ip::public_ip;

/// Borrowed publication/install guards must not escape to a detached worker.
/// Hand the runtime worker back while waiting for the synchronous commit.
pub(crate) fn blocking_section<T>(work: impl FnOnce() -> T) -> T {
  use tokio::runtime::{Handle, RuntimeFlavor};
  if Handle::try_current().is_ok_and(|h| h.runtime_flavor() == RuntimeFlavor::MultiThread) {
    tokio::task::block_in_place(work)
  } else {
    work()
  }
}
