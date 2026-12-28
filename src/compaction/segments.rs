//! Local summaries are a cutover operation, never a companion of a normal model/tool step.
//! Plan over one immutable capture. Only the coordinator writes the contiguous result prefix.
use super::{
  CutoverPlan, Failure, check_cancelled, collect_assistant_content, constrain_text_call,
  count_kept_prefix, measure,
};
use crate::executor::{
  ExecutionControl,
  model::{ContinuationBudget, ModelCaller, ModelResult, execute_model},
  observe::{deliver_new_events, record_and_deliver},
};
use crate::{
  protocol::{
    ContentBlock, Message, Request,
    model_use::{
      context::find_replay_unit_boundaries, stream::IncompleteReason, tool::tool_result_text,
    },
  },
  session::{
    EntryRequest, RunOutcome, Session, SessionEvent, TokenMeasurement, TokenMeasurementSource,
    statistics::CallObservation,
  },
};
use futures_util::stream::{FuturesUnordered, StreamExt};
use std::collections::BTreeMap;

// Bound both simultaneous requests and total billable summaries per cutover. A very
// small segment setting must not fan out into one paid request per historical turn.
const PARALLELISM: usize = 4;
const MAX_SUMMARIES: usize = 8;

#[derive(Clone, Copy)]
struct Span {
  start: usize,
  end: usize,
  measurement: TokenMeasurement,
}

/// Count at most the first closed unit remotely. Use calibrated local weights to split
/// the rest in one pass, without rebuilding ever longer requests for each boundary.
async fn plan_spans(
  caller: &impl ModelCaller,
  control: &ExecutionControl,
  plan: &CutoverPlan,
  start: usize,
  observed: usize,
) -> Result<Vec<Span>, Failure> {
  let messages = plan.context.messages();
  let config = &plan.config;
  if start >= observed {
    return Ok(Vec::new());
  }
  let eligible = messages[start..observed]
    .iter()
    .position(|message| matches!(message, Message::UpstreamCompaction { .. }))
    .map_or(observed, |offset| start + offset);
  let cuts = find_replay_unit_boundaries(messages)?;
  let ends = &cuts[cuts.partition_point(|&i| i <= start)..cuts.partition_point(|&i| i <= eligible)];
  let Some(&first) = ends.first() else { return Ok(Vec::new()) };
  // The size probe flattens visible content into one message (no hidden tool
  // payloads). Charge that message's framing once, not once per replay unit.
  let settings = &plan.context.projection().settings;
  let frame = config.estimator.estimate_request(&build_span_request(settings, &[]));
  let mut weights = Vec::with_capacity(ends.len());
  let (mut previous, mut total) = (start, frame);
  for &end in ends {
    check_cancelled(control)?;
    let unit = build_span_request(settings, &messages[previous..end]);
    let weight = config.estimator.estimate_request(&unit).saturating_sub(frame);
    weights.push(weight);
    total = total.saturating_add(weight);
    previous = end;
  }
  let scaled = |tokens: u64, ratio: Option<f64>| match ratio {
    Some(ratio) => TokenMeasurement {
      tokens: (tokens as f64 * ratio).ceil() as u64,
      source: TokenMeasurementSource::CalibratedEstimate,
    },
    None => TokenMeasurement { tokens, source: TokenMeasurementSource::Estimate },
  };
  if total.max(scaled(total, plan.calibration).tokens) < config.segment_tokens {
    return Ok(Vec::new());
  }
  let probe = build_span_request(settings, &messages[start..first]);
  let measured = measure(caller, control, config, &probe, plan.calibration).await?;
  let local = config.estimator.estimate_request(&probe);
  let ratio = if local > 0 && matches!(measured.source, TokenMeasurementSource::ProviderCount) {
    Some(measured.tokens as f64 / local as f64)
  } else {
    plan.calibration
  };
  let mut spans = Vec::new();
  let (mut begin, mut weight) = (start, frame);
  for (&end, unit) in ends.iter().zip(weights) {
    weight = weight.saturating_add(unit);
    let measurement = if end == first { measured } else { scaled(weight, ratio) };
    if measurement.tokens >= config.segment_tokens {
      spans.push(Span { start: begin, end, measurement });
      begin = end;
      weight = frame;
    }
  }
  // Preserve the short raw tail. If there are many complete spans, distribute them
  // across the call budget instead of summarizing the first eight and losing the rest.
  if spans.len() <= MAX_SUMMARIES {
    return Ok(spans);
  }
  Ok(
    (0..MAX_SUMMARIES)
      .map(|i| {
        let group = &spans[i * spans.len() / MAX_SUMMARIES..(i + 1) * spans.len() / MAX_SUMMARIES];
        let start = group[0].start;
        let end = group.last().unwrap().end;
        let measurement = if group.len() == 1 {
          group[0].measurement
        } else {
          let merged = build_span_request(settings, &messages[start..end]);
          config.estimator.measure(&merged, ratio)
        };
        Span { start, end, measurement }
      })
      .collect(),
  )
}

/// Materialize a request only when its slot is free. A fast later span may release
/// its slot while an earlier one is still streaming, but it cannot advance the cursor.
pub(super) async fn summarize(
  caller: &impl ModelCaller,
  session: &mut Session,
  control: &ExecutionControl,
  delivered: &mut u64,
  observe: &mut (impl FnMut(&SessionEvent) + Send),
  plan: &CutoverPlan,
) -> Result<(), Failure> {
  check_cancelled(control)?;
  let context = plan.context.projection();
  let observed = plan.observed.min(context.messages.len());
  // Prior versions and interrupted cutovers may have committed a usable prefix.
  let mut cursor = session
    .get_standby_generation()?
    .summarized_end(&plan.active)
    .map(|end| end as usize)
    .unwrap_or_else(|| {
      (plan.active.compaction_cursor as usize).max(count_kept_prefix(&context.messages))
    });
  let spans = plan_spans(caller, control, plan, cursor, observed).await?;
  if spans.is_empty() {
    return Ok(());
  }
  let mut spans = spans.into_iter();
  // The requests share their observed prefix. Extract each visible locator once,
  // especially for large tool results that would otherwise be serialized repeatedly.
  let excerpts: Vec<_> = context.messages[..observed].iter().map(describe_entry).collect();
  let excerpts = excerpts.as_slice();
  let limits = session.get_config().run.budget;
  let budget = ContinuationBudget::Bounded {
    segments: limits.mandatory_summary_segments,
    output_tokens: limits.mandatory_summary_output_tokens,
  };
  let mut pending = FuturesUnordered::new();
  let mut ready = BTreeMap::new();
  let mut children = BTreeMap::new();
  let mut failed = false;
  loop {
    while !failed
      && !control.is_cancelled()
      && pending.len() < PARALLELISM
      && let Some(span) = spans.next()
    {
      record_and_deliver(
        session,
        delivered,
        observe,
        SessionEvent::CompactionSummaryStarted {
          source_start: span.start as u64,
          source_end: span.end as u64,
          measurement: span.measurement,
        },
      )?;
      let child = control.child();
      children.insert(span.start, child.clone());
      let guard = child.cancel_on_drop();
      pending.push(async move {
        let _guard = guard;
        let result = execute_span(caller, &child, context, excerpts, span, budget).await;
        (span, result)
      });
    }
    let Some((span, result)) = pending.next().await else { break };
    children.remove(&span.start);
    if result.0.is_err() {
      failed = true;
      // Earlier spans may still commit. Nothing beyond this gap can.
      for (_, child) in children.range(span.end..) {
        child.cancel()
      }
    }
    ready.insert(span.start, (span.end, result));
    // Drain cancelled requests through the normal stream settlement path.
    // A later failure must never replace the earliest failure or move the cursor.
    while !control.is_cancelled() && ready.get(&cursor).is_some_and(|(_, r)| r.0.is_ok()) {
      let Some((end, (Ok(summary), Some(observation)))) = ready.remove(&cursor) else {
        unreachable!()
      };
      session.append_standby_summary(
        plan.active.id,
        cursor as u64,
        end as u64,
        summary,
        observation,
        observed as u64,
      )?;
      deliver_new_events(session, delivered, observe)?;
      cursor = end;
    }
  }
  let mut failure = None;
  for (_, (result, observation)) in ready.into_values() {
    if let Some(observation) = observation {
      session.record_unused_summary(observation, observed as u64, super::call_status(&result))?;
    }
    if failure.is_none() {
      failure = result.err()
    }
  }
  check_cancelled(control)?;
  if let Some(outcome) = failure {
    record_and_deliver(
      session,
      delivered,
      observe,
      SessionEvent::CompactionSummaryFailed { outcome: outcome.clone() },
    )?;
    return Err(Failure::Outcome(outcome));
  }
  Ok(())
}

async fn execute_span(
  caller: &impl ModelCaller,
  control: &ExecutionControl,
  context: &EntryRequest,
  excerpts: &[Option<Excerpt>],
  span: Span,
  budget: ContinuationBudget,
) -> (Result<Message, RunOutcome>, Option<CallObservation>) {
  let mut request = build_summary_request(context, excerpts, span.start, span.end);
  constrain_text_call(caller, &mut request);
  budget.cap_request(caller, &mut request);
  match control.run_until_cancelled(caller.validate_request(&request)).await {
    None => return (Err(RunOutcome::Interrupted), None),
    Some(Err(error)) => return (Err(RunOutcome::Failed(error)), None),
    Some(Ok(())) => {}
  }
  let (result, observation) =
    execute_model(caller, &request, control, None, None, budget, &mut |_| {}).await;
  let message = (|| {
    let response = match result {
      ModelResult::Complete(response, _) => response,
      ModelResult::Interrupted(_) => return Err(RunOutcome::Interrupted),
      ModelResult::Failed(RunOutcome::StreamFailed(partial)) => {
        if let IncompleteReason::Failed(error) = &partial.reason {
          return Err(RunOutcome::Failed(error.clone()));
        }
        return Err(RunOutcome::StreamFailed(partial));
      }
      ModelResult::Failed(outcome) => return Err(outcome),
    };
    let content = collect_assistant_content(&response, "summary")?;
    Ok(Message::User { metadata: Default::default(), content })
  })();
  (message, Some(observation))
}

const SUMMARY_EXCERPT_CHARS: usize = 240;
type Excerpt = (&'static str, String);

/// Replay the observed conversation prefix and the current request-only instruction for prompt
/// caching, then name the span to summarize by its first and last entries. Tool declarations,
/// reasoning and cache settings stay intact; the caller
/// constrains tool selection separately so a summary cannot continue the task.
fn build_summary_request(
  context: &EntryRequest,
  excerpts: &[Option<Excerpt>],
  start: usize,
  end: usize,
) -> Request {
  let instruction = context.instruction().and_then(describe_entry);
  let describe = |position: usize| {
    let target = excerpts[position].as_ref()?;
    let (kind, excerpt) = target;
    // The request-only instruction can be a match too, but is never a span boundary.
    let leading = usize::from(instruction.as_ref() == Some(target));
    let matches =
      |items: &[Option<Excerpt>]| items.iter().flatten().filter(|item| *item == target).count();
    let occurrence = leading + matches(&excerpts[..=position]);
    let total = leading + matches(excerpts);
    let excerpt = serde_json::to_string(excerpt).expect("a string serializes");
    Some(if total > 1 {
      format!(
        "the {kind} entry whose visible excerpt is {excerpt} (occurrence {occurrence} of {total} with that excerpt)"
      )
    } else {
      format!("the {kind} entry whose visible excerpt is {excerpt}")
    })
  };
  let first =
    (start..end).find_map(describe).unwrap_or_else(|| "the first unsummarized entry".into());
  let last = (start..end).rev().find_map(describe).unwrap_or_else(|| first.clone());
  let instruction = format!(
    "Produce compact replacement context for one span of the conversation above.\n\nStart at {first}. Stop after {last}.\n\nPreserve the information you consider important. Do not summarize or restate entries before the start boundary or after the end boundary. Do not call tools or continue the task. Return only the replacement summary."
  );
  let prompt = Message::User {
    metadata: serde_json::json!({"source":"wish_request_compaction","instruction_title":"上下文压缩指令"}),
    content: vec![ContentBlock::Text { text: instruction }],
  };
  let mut request =
    context.request_with(context.messages[..excerpts.len()].iter().cloned().chain([prompt]));
  // A summary can run long. Stream it so the first-byte deadline covers only upstream admission.
  request.stream = true;
  request
}

/// The kind and whitespace-normalized opening of an entry the model can see.
fn describe_entry(message: &Message) -> Option<Excerpt> {
  let text = |content: &[ContentBlock]| {
    content
      .iter()
      .map(|block| match block {
        ContentBlock::Text { text } => text.as_str(),
        ContentBlock::Image { .. } | ContentBlock::ImageRef { .. } => "[image]",
        ContentBlock::Media { .. } | ContentBlock::MediaRef { .. } => "[media]",
      })
      .collect::<Vec<_>>()
      .join(" ")
  };
  let (kind, raw) = match message {
    Message::User { content, .. } => ("user", text(content)),
    Message::Assistant { content, .. } => ("assistant", text(content)),
    Message::System { content, .. } | Message::Developer { content, .. } => {
      ("instruction", text(content))
    }
    Message::ToolUse { name, arguments, .. } => ("tool call", format!("{name} {arguments}")),
    Message::ToolResult { name, content, .. } => {
      ("tool result", format!("{name} {}", tool_result_text(content)))
    }
    Message::Reasoning { .. } | Message::UpstreamCompaction { .. } => return None,
  };
  let excerpt: String = raw
    .split_whitespace()
    .collect::<Vec<_>>()
    .join(" ")
    .chars()
    .take(SUMMARY_EXCERPT_CHARS)
    .collect();
  (!excerpt.is_empty()).then_some((kind, excerpt))
}

/// A span flattened into one message, only to measure it against `segment_tokens`.
fn build_span_request(original: &Request, messages: &[Message]) -> Request {
  let mut blocks = Vec::new();
  for message in messages {
    let (role, content) = match message {
      Message::User { content, .. } => ("user", content.clone()),
      Message::Assistant { content, .. } => ("assistant", content.clone()),
      Message::System { content, .. } | Message::Developer { content, .. } => {
        ("instruction", content.clone())
      }
      Message::Reasoning { plaintext, .. } => {
        ("reasoning", vec![ContentBlock::Text { text: plaintext.clone() }])
      }
      Message::ToolUse { name, arguments, .. } => {
        ("tool call", vec![ContentBlock::Text { text: format!("{name}: {arguments}") }])
      }
      Message::ToolResult { name, content, .. } => (
        "tool result",
        vec![ContentBlock::Text { text: format!("{name}: {}", tool_result_text(content)) }],
      ),
      Message::UpstreamCompaction { .. } => {
        ("opaque context", vec![ContentBlock::Text { text: "[opaque upstream context]".into() }])
      }
    };
    blocks.push(ContentBlock::Text { text: format!("[{role}]\n") });
    blocks.extend(content);
  }
  Request {
    stream: true,
    model: original.model.clone(),
    conversation: vec![Message::User { metadata: Default::default(), content: blocks }],
    tools: Vec::new(),
    tool_choice: None,
    max_output_tokens: original.max_output_tokens,
    reasoning: original.reasoning.clone(),
    cache: None,
  }
}
