//! Shared admission and shutdown signal. No dependency on App or session state.
use crate::application::error::ApplicationError;
use std::sync::Mutex;
use tokio_util::{sync::CancellationToken, task::TaskTracker};

/// Startup to shutdown. Shutdown begins by refusing new work and cancelling long waits, then waits
/// for every background task before storage closes.
pub struct Lifecycle {
  /// Cancelled when shutdown begins.
  pub stop: CancellationToken,
  /// Every background task: operations, schedulers, samplers, login and refresh workers.
  pub tasks: TaskTracker,
  /// Set when shutdown begins. Starting an operation holds it, so none starts after; never held
  /// across awaits.
  closing: Mutex<bool>,
}
impl Lifecycle {
  pub(super) fn new() -> Self {
    Self { stop: CancellationToken::new(), tasks: TaskTracker::new(), closing: Mutex::new(false) }
  }
  pub fn require_open(&self) -> Result<(), ApplicationError> {
    if *self.closing.lock().unwrap() { Err(ApplicationError::shutting_down()) } else { Ok(()) }
  }
  /// Runs `register` unless shutdown has begun, which waits for it to finish.
  pub fn while_open<T>(&self, register: impl FnOnce() -> T) -> Option<T> {
    let closing = self.closing.lock().unwrap();
    (!*closing).then(register)
  }
  /// Awaits `future`, unless shutdown begins first.
  pub async fn until_shutdown<F: Future>(&self, future: F) -> Result<F::Output, ApplicationError> {
    tokio::select! {
      _ = self.stop.cancelled() => Err(ApplicationError::shutting_down()),
      output = future => Ok(output),
    }
  }
  pub(super) fn begin_shutdown(&self) {
    *self.closing.lock().unwrap() = true;
    self.stop.cancel();
  }
}
