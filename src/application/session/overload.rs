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
use std::sync::{Arc, Mutex};

type Wire = <SessionModel as ModelCaller>::Stream;
// One rendezvous per run. No background reader or writer can outlive the
// operation. A successor is handed back only at its response.created frame.
#[derive(Default)]
pub(super) struct SteeringSlot {
  ready: Mutex<Option<tokio::sync::oneshot::Sender<String>>>,
  result: Mutex<Option<Option<Box<Wire>>>>,
}
impl SteeringSlot {
  pub fn offer(&self, text: &str) -> bool {
    self.ready.lock().unwrap().take().is_some_and(|tx| tx.send(text.to_owned()).is_ok())
  }
  pub fn take(self: &Arc<Self>) -> Result<Option<TurnStream>, Error> {
    let next = self.result.lock().unwrap().take().ok_or_else(crate::client::steering::unknown)?;
    Ok(next.map(|wire| {
      let mut stream = TurnStream { wire: Some(wire), restart: None, slot: None, yielded: false };
      stream.arm(self);
      stream
    }))
  }
}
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
  slot: Option<Arc<SteeringSlot>>,
  yielded: bool,
  wire: Option<Box<Wire>>,
  restart: Option<Box<Restart>>,
}
impl TurnStream {
  pub(super) fn arm(&mut self, slot: &Arc<SteeringSlot>) {
    if let Some(tx) = self.wire.as_mut().and_then(|wire| wire.enable_steering()) {
      *slot.ready.lock().unwrap() = Some(tx);
      self.slot = Some(slot.clone());
    }
  }
  pub fn plain(call: CallResponse<Wire>) -> CallResponse<Self> {
    match call {
      CallResponse::Complete(r) => CallResponse::Complete(r),
      CallResponse::Stream(w) => CallResponse::Stream(Self {
        wire: Some(Box::new(w)),
        restart: None,
        slot: None,
        yielded: false,
      }),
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
      Ok(w) => Some(Box::new(w)),
      Err(e) => {
        restart.reject(e)?;
        None
      }
    };
    Ok(CallResponse::Stream(Self { wire, restart: Some(restart), slot: None, yielded: false }))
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
  fn yielded_for_steering(&self) -> bool {
    self.yielded
  }
  async fn next(&mut self) -> Result<Option<StreamEvent>, Error> {
    if let Some(slot) = &self.slot {
      if self.yielded {
        return Ok(None);
      }
      let wire = self.wire.as_mut().unwrap();
      if let Some(r) = &mut self.restart
        && r.checkpoint
      {
        r.checkpoint = false;
        return Ok(Some(StreamEvent::Checkpoint { revision: 0 }));
      }
      let event = Box::pin(wire.next()).await;
      if let Ok(Some(StreamEvent::Usage(usage))) = &event
        && let Some(r) = &mut self.restart
      {
        r.current = *usage;
      }
      if wire.steer_submitted() && !matches!(event, Ok(Some(_))) {
        self.yielded = true;
        if wire.steer_declined() {
          *slot.result.lock().unwrap() = Some(None);
        } else if wire.begin_successor() {
          *slot.result.lock().unwrap() = Some(self.wire.take());
        }
        // Missing acknowledgement or broken socket: no overloaded retry,
        // and no socket reuse. The executor will preserve the partial turn.
        return Ok(None);
      }
      match event {
        Err(e) if self.restart.is_some() => {
          self.restart.as_mut().unwrap().reject(e)?;
          self.wire.take();
          self.slot = None;
          return Ok(Some(StreamEvent::Rewind { revision: 0 }));
        }
        _ => return event,
      }
    }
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
          Ok(CallResponse::Stream(w)) => self.wire = Some(Box::new(w)),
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
