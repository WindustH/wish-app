//! Only a terminal Responses overload is an explicit rejection, not an ambiguous
//! disconnect. Retry within the *unaccepted model turn*, never replay a tool or
//! start another run. Native resume, compaction and side calls remain separate.
use crate::application::session_model::SessionModel;
use crate::{
  executor::model::{CallResponse, ModelCaller, ModelStream},
  protocol::{
    Request, StreamAccumulator, StreamEvent, Usage,
    error::Error,
    model_use::{ModelUseProtocol, incremental::IncrementalProtocol, recovery::sum_usage},
  },
  utils::retry::{RetryPolicy, WaitBudget},
};
use std::sync::Arc;

type Wire = <SessionModel as ModelCaller>::Stream;
struct Restart {
  model: Arc<SessionModel>,
  request: Request,
  generation: usize,
  attempt: u32,
  budget: WaitBudget,
  delay: Option<u64>,
  waiting: bool,
  checkpoint: bool,
  spent: Usage,
  current: Usage,
}
pub struct TurnStream {
  wire: Option<Wire>,
  restart: Option<Box<Restart>>,
}
impl TurnStream {
  pub fn plain(call: CallResponse<Wire>) -> CallResponse<Self> {
    match call {
      CallResponse::Complete(r) => CallResponse::Complete(r),
      CallResponse::Stream(w) => CallResponse::Stream(Self { wire: Some(w), restart: None }),
    }
  }
  pub async fn open(
    model: Arc<SessionModel>,
    request: &Request,
    generation: usize,
  ) -> Result<CallResponse<Self>, Error> {
    let eligible = request.stream
      && matches!(model.get_model_use_protocol(), Some(ModelUseProtocol::OpenAiResponses(_)))
      && matches!(
        model.incremental_protocol(true),
        None | Some(IncrementalProtocol::Responses | IncrementalProtocol::ResponsesWebsocket)
      );
    // Mutable upstream conversation/thread handles cannot safely be replayed.
    let first = Box::pin(model.call_turn(request, generation)).await;
    if !eligible {
      return first.map(Self::plain);
    }
    let wire = match first {
      Ok(CallResponse::Complete(r)) => return Ok(CallResponse::Complete(r)),
      Ok(CallResponse::Stream(w)) => Ok(w),
      Err(e) => Err(e),
    };
    let mut restart = Box::new(Restart {
      model,
      request: request.clone(),
      generation,
      attempt: 0,
      budget: Default::default(),
      delay: None,
      waiting: false,
      checkpoint: true,
      spent: Usage::default(),
      current: Usage::default(),
    });
    let wire = match wire {
      Ok(w) => Some(w),
      Err(e) => {
        restart.reject(e)?;
        None
      }
    };
    Ok(CallResponse::Stream(Self { wire, restart: Some(restart) }))
  }
}
impl Restart {
  fn reject(&mut self, err: Error) -> Result<(), Error> {
    if self.attempt >= 2
      || !matches!(&err,Error::Upstream{status:None,code:Some(code),..} if code=="server_is_overloaded")
    {
      return Err(err);
    }
    let delay =
      RetryPolicy::model().calculate_backoff_ms(self.attempt + 1, err.get_retry_after_ms());
    if !self.budget.admit(delay) {
      return Err(err);
    }
    self.attempt += 1;
    self.delay = Some(delay);
    self.spent = sum_usage(self.spent, self.current);
    self.current = Usage::default();
    Ok(())
  }
}
impl ModelStream for TurnStream {
  fn create_accumulator(&self) -> StreamAccumulator {
    if let Some(w) = &self.wire {
      return w.create_accumulator();
    }
    StreamAccumulator::for_protocol(
      self.restart.as_ref().unwrap().model.get_model_use_protocol().unwrap(),
    )
  }
  async fn next(&mut self) -> Result<Option<StreamEvent>, Error> {
    let Some(restart) = self.restart.as_mut() else {
      return self.wire.as_mut().unwrap().next().await;
    };
    if restart.checkpoint {
      restart.checkpoint = false;
      return Ok(Some(StreamEvent::Checkpoint { revision: 0 }));
    }
    loop {
      if let Some(delay_ms) = restart.delay {
        if !restart.waiting {
          restart.waiting = true;
          return Ok(Some(StreamEvent::Recovering { attempt: restart.attempt, delay_ms }));
        }
        tokio::time::sleep(std::time::Duration::from_millis(delay_ms)).await;
        restart.waiting = false;
        restart.delay = None;
        // No accepted checkpoint: reconstruct from the original logical input. In
        // particular never continue from a failed response id or a half-used socket.
        match Box::pin(restart.model.call_turn(&restart.request, restart.generation)).await {
          Ok(CallResponse::Stream(w)) => self.wire = Some(w),
          Ok(CallResponse::Complete(_)) => {
            return Err(Error::Malformed("expected a stream on retry".into()));
          }
          Err(e) => {
            restart.reject(e)?;
            continue;
          }
        }
      }
      match self.wire.as_mut().unwrap().next().await {
        Err(e) => {
          restart.reject(e)?;
          self.wire.take();
          return Ok(Some(StreamEvent::Rewind { revision: 0 }));
        }
        Ok(Some(StreamEvent::Usage(usage))) => {
          restart.current = usage;
          return Ok(Some(StreamEvent::Usage(sum_usage(restart.spent, usage))));
        }
        result => return result,
      }
    }
  }
}
