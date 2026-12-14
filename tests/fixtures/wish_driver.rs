//! The agent and budget scenarios exercise Wish policy, not the policy-free Core default loop.
pub use crate::compaction;
pub use wish_core::executor::*;
use crate::session::{RunOutcome, Session, SessionError, SessionEvent};

pub async fn run(
  caller: &impl model::ModelCaller,
  session: &mut Session,
  executor: &impl tool::ToolExecutor,
  control: &ExecutionControl,
  observe: impl FnMut(&SessionEvent) + Send,
) -> Result<RunOutcome, SessionError> {
  compaction::run_with_boundary(
    caller, session, executor, control, observe, NoBoundary, &compaction::FailedSpans::default(),
  ).await
}
