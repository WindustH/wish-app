//! A local cutover's new context: standby plus the tail of the active context it has not
//! summarized, its oldest complete units removed until it fits the target.
use super::{Failure, check_cancelled, measure, trigger::CutoverPlan};
use crate::executor::{ExecutionControl, model::ModelCaller};
use crate::{
  protocol::error::Error,
  session::{CompactionReason, ContextSnapshot, EntryId, Generation, Session, SessionError},
};

const MAX_COUNT_PROBES: usize = 8;

/// Standby plus the active tail it has not summarized, or the active context itself.
/// The returned cursor is the first candidate entry still eligible for a summary.
fn build_candidate(
  session: &Session,
  active: &Generation,
  context: ContextSnapshot,
) -> Result<(Vec<EntryId>, ContextSnapshot, usize), Failure> {
  let standby = session.get_standby_generation()?;
  let Some(end) = standby.summarized_end(active) else {
    return Ok((context.entries().to_vec(), context, active.compaction_cursor as usize));
  };
  let tail = context.entries().get(end as usize..).ok_or(SessionError::StaleGeneration)?;
  let mut entries = session.reader().read_generation_entry_ids(standby.id)?;
  let cursor = entries.len();
  entries.extend_from_slice(tail);
  Ok((context.entries().to_vec(), session.project(entries)?, cursor))
}

/// Switches to the smallest structurally complete candidate that fits `target_tokens`, keeping
/// the fixed prefix verbatim. A `Usage` or `Manual` cutover whose candidate already fits changes
/// nothing; a rejected context has to change.
pub(super) async fn trim_context(
  caller: &impl ModelCaller,
  session: &mut Session,
  control: &ExecutionControl,
  plan: CutoverPlan,
) -> Result<(), Failure> {
  let CutoverPlan { reason, active, context, config, calibration, .. } = plan;
  let (original, initial, compaction_cursor) = build_candidate(session, &active, context)?;
  // A foreign encrypted item with a readable handoff is also pinned by Wish.
  let fixed = super::count_kept_prefix(initial.messages());
  let boundaries = initial.context().replay_boundaries()?;
  let boundaries: Vec<_> = std::iter::once(fixed)
    .chain(boundaries.into_iter().filter(|end| *end > fixed && *end < initial.messages().len()))
    .filter(|end| {
      !(matches!(reason, CompactionReason::ContextRejected)
        && *end == fixed
        && initial.entries() == original)
    })
    .collect();
  // Bounded binary search counts only complete, protocol-valid candidates. Keep an actual
  // fitting measurement; an estimate alone never authorizes a provider-counted cutover.
  let (mut low, mut high, mut probes) = (0, boundaries.len(), 0);
  let mut fitting = None;
  while low < high && probes < MAX_COUNT_PROBES {
    check_cancelled(control)?;
    // Reserve the final probe for the smallest valid tail if no fitting candidate is known.
    let final_probe = probes + 1 == MAX_COUNT_PROBES && fitting.is_none();
    let pivot = if final_probe { high - 1 } else { low + (high - low) / 2 };
    let mut index = pivot;
    let candidate = loop {
      check_cancelled(control)?;
      let mut view = initial.slice(0..fixed)?;
      view.extend(boundaries[index]..initial.entries().len())?;
      let request = initial.projection().request_with(view.messages().cloned());
      if caller.validate_request(&request).await.is_ok() {
        break Some(request);
      }
      // Invalid candidates cost no network requests. Exhausting the right half leaves
      // the left half searchable instead of incorrectly skipping an earlier valid context.
      if final_probe {
        if index == low {
          break None;
        }
        index -= 1;
      } else {
        index += 1;
        if index == high {
          break None;
        }
      }
    };
    let Some(request) = candidate else {
      high = if final_probe { low } else { pivot };
      continue;
    };
    let remove_end = boundaries[index];
    probes += 1;
    let measurement = measure(caller, control, &config, &request, calibration).await?;
    if measurement.tokens > config.target_tokens {
      low = index + 1;
    } else {
      fitting = Some((remove_end, measurement));
      high = index;
    }
  }
  if let Some((remove_end, measurement)) = fitting {
    if initial.entries()[..fixed].iter().chain(&initial.entries()[remove_end..]).eq(&original) {
      return Ok(());
    }
    check_cancelled(control)?;
    let mut kept = initial.slice(0..fixed)?;
    kept.extend(remove_end..initial.entries().len())?;
    session.commit_local_compaction(
      kept,
      (fixed + compaction_cursor.saturating_sub(remove_end)) as u64,
      (remove_end - fixed) as u64,
      crate::session::ContextChange { measurement, reason, annotate: super::marker::annotate },
    )?;
    return Ok(());
  }
  Err(Error::Build("compaction target cannot accommodate the fixed prompt and a protocol-valid remaining context".into()).into())
}
