//! Wish context management at execution boundaries. Core owns all model and tool actions.
use crate::{
  executor::{
    BoundaryResult, ExecutionControl, RunBoundary, StepOutcome, Steps, deliver_new_events,
    model::ModelCaller, run_scoped, tool::ToolExecutor,
  },
  session::{CompactionReason, RunOutcome, Session, SessionError, SessionEvent, SessionState},
};
pub async fn run_with_boundary(
  model_caller: &impl ModelCaller,
  session: &mut Session,
  tool_executor: &impl ToolExecutor,
  control: &ExecutionControl,
  mut observe: impl FnMut(&SessionEvent) + Send,
  boundary: impl RunBoundary,
) -> Result<RunOutcome, SessionError> {
  session.require_stable()?;
  if matches!(session.get_state(), SessionState::Suspended { .. }) {
    return Err(SessionError::Suspended);
  }
  session.get_config().run.budget.validate()?;
  run_scoped(session, control, async |session, control| {
    run_session(model_caller, session, tool_executor, control, &mut observe, boundary).await
  })
  .await
}

async fn run_session(
  model_caller: &impl ModelCaller,
  session: &mut Session,
  tool_executor: &impl ToolExecutor,
  control: &ExecutionControl,
  mut observe: impl FnMut(&SessionEvent) + Send,
  mut boundary: impl RunBoundary,
) -> Result<RunOutcome, SessionError> {
  let mut steps = Steps::new(session)?;
  // A compacted request can still exceed the provider's real window. Only one automatic
  // recovery is allowed until a conversation call makes progress. A new run may try afresh.
  let mut recovered_context = false;
  loop {
    if session.get_state().is_stable()
      && matches!(
        boundary.apply(session, control, &mut steps.delivered, &mut observe).await?,
        BoundaryResult::Interrupted
      )
    {
      return finish_interrupted(session, &mut steps.delivered, &mut observe);
    }
    steps.collect(session, &mut observe)?;
    if let SessionState::Ready { needs_model, .. } = session.get_state()
      && (*needs_model || session.has_queued_input()?)
      && !control.is_cancelled()
      && let Some(plan) = super::find_cutover(session, None)?
    {
      let cutover =
        super::cutover(model_caller, session, control, &mut steps.delivered, &mut observe, plan);
      if let Some(outcome) = cutover.await? {
        return Ok(outcome);
      }
    }
    steps.estimator = session.get_config().compaction.as_ref().map(|config| config.estimator);
    match steps.step(model_caller, session, tool_executor, control, &mut observe, &mut ()).await? {
      StepOutcome::Finished(outcome) => return Ok(outcome),
      StepOutcome::Tools => {}
      StepOutcome::Model => recovered_context = false,
      StepOutcome::ContextRejected => {
        if !recovered_context
          && session.get_config().compaction.is_some()
          && !control.is_cancelled()
        {
          recovered_context = true;
          recover_context_rejection(
            model_caller,
            session,
            control,
            &mut steps.delivered,
            &mut observe,
          )
          .await?;
        }
      }
    }
  }
}
/// Finishes the run as interrupted and delivers what that recorded.
fn finish_interrupted(
  session: &mut Session,
  delivered: &mut u64,
  observe: &mut (impl FnMut(&SessionEvent) + Send),
) -> Result<RunOutcome, SessionError> {
  session.finish_run(RunOutcome::Interrupted)?;
  deliver_new_events(session, delivered, observe)?;
  Ok(RunOutcome::Interrupted)
}

/// Compacts after the model rejected the context as too long. The failed call already finished
/// the run; a new generation resumes it, otherwise that failure stands.
async fn recover_context_rejection(
  model_caller: &impl ModelCaller,
  session: &mut Session,
  control: &ExecutionControl,
  delivered: &mut u64,
  observe: &mut (impl FnMut(&SessionEvent) + Send),
) -> Result<(), SessionError> {
  let previous = session.get_active_generation()?.id;
  super::force_cutover(
    model_caller,
    session,
    control,
    delivered,
    observe,
    CompactionReason::ContextRejected,
  )
  .await?;
  if session.get_active_generation()?.id != previous {
    session.resume()?;
  }
  Ok(())
}
