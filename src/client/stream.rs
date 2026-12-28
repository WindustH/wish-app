//! One streamed call in flight: the body's records decoded into the protocol's normalized events.
use super::steering::{self, Decision, Steering};
use super::{AttemptObserver, stream_recovery::Recovery};
use crate::{
  executor::model::ModelStream,
  protocol::error::Error,
  protocol::{
    StreamAccumulator, StreamEvent,
    account_state::AccountState,
    attempt::{ReplyStream, Transport},
    model_use::{ModelUseProtocol, stream::StreamDecoder},
  },
  transport::RecordStream,
};
use std::collections::VecDeque;

pub struct EventStream<T: Transport> {
  pub(super) steering: Option<Steering>,
  steering_rx: Option<tokio::sync::oneshot::Receiver<String>>,
  automatic: Option<String>,
  reading_head: bool,
  pub(super) socket: Option<crate::transport::ResponseFrames>,
  pub(super) turn: Option<super::turn::TurnAttempt>,
  pub(super) recovery: Option<Recovery>,
  transport: std::sync::Arc<T>,
  observer: Option<Box<dyn AttemptObserver>>,
  account_protocol: Option<super::AccountStateProtocol>,
  account_observer: Option<super::AccountObserver>,
  protocol: ModelUseProtocol,
  records: Option<RecordStream<T::Stream>>,
  decoder: StreamDecoder,
  pending: VecDeque<StreamEvent>,
  done: bool,
  /// The reading the reply head carried.
  pub(super) account_state: Option<AccountState>,
}

impl<T: Transport + Send + Sync> EventStream<T> {
  pub(super) fn new(
    transport: std::sync::Arc<T>,
    records: Option<RecordStream<T::Stream>>,
    protocol: ModelUseProtocol,
    observer: Option<Box<dyn AttemptObserver>>,
    account_state: Option<AccountState>,
    account_protocol: Option<super::AccountStateProtocol>,
    account_observer: Option<super::AccountObserver>,
  ) -> Self {
    Self {
      transport,
      steering: None,
      steering_rx: None,
      automatic: None,
      reading_head: false,
      recovery: None,
      socket: None,
      turn: None,
      observer,
      account_protocol,
      account_observer,
      protocol,
      records,
      decoder: protocol.create_stream_decoder(),
      pending: VecDeque::new(),
      done: false,
      account_state,
    }
  }

  /// A caller-owned accumulator with this wire's interruption replay rules and reply metadata.
  pub fn create_accumulator(&self) -> StreamAccumulator {
    StreamAccumulator::for_protocol(self.protocol).with_account_state(self.account_state.clone())
  }

  pub(crate) fn enable_steering(&mut self) -> Option<tokio::sync::oneshot::Sender<String>> {
    if self.done || self.steering.as_ref()?.parent.is_none() || self.socket.is_none() {
      return None;
    }
    let (tx, rx) = tokio::sync::oneshot::channel();
    self.steering_rx = Some(rx);
    Some(tx)
  }
  pub(crate) fn steer_submitted(&self) -> bool {
    self.steering.as_ref().is_some_and(|s| s.submitted)
  }
  pub(crate) fn steer_declined(&self) -> bool {
    self.steering.as_ref().is_some_and(|s| s.declined)
  }
  pub(crate) fn begin_successor(&mut self) -> bool {
    let Some(id) = self.automatic.take() else { return false };
    let previous = self.steering.take().unwrap();
    self.steering = Some(previous.successor(id.clone()));
    if let Some(turn) = &self.turn {
      *turn.returned.lock().unwrap() = Some(id);
    }
    self.decoder = self.protocol.create_stream_decoder();
    self.done = false;
    true
  }
  /// Abandon local reading without flushing parsers or synthesizing a normal EOF.
  /// This does not confirm remote cancellation or stop upstream billing.
  pub fn abort(self) {
    drop(self);
  }

  /// The next normalized event, or `None` at the end of the stream.
  ///
  /// Reading stops at the protocol's terminal event even if the body keeps going: nothing after it
  /// is trustworthy, and the accumulator would reject it anyway.
  pub async fn next(&mut self) -> Result<Option<StreamEvent>, Error> {
    loop {
      if let Some(event) = self.pending.pop_front() {
        return Ok(Some(event));
      }
      if self.done {
        return Ok(None);
      }
      if self.recovery.as_ref().is_some_and(|r| r.waiting.is_some()) {
        self.reopen().await?;
        continue;
      }
      if self.recovery.as_ref().is_some_and(|r| r.continuation) {
        self.schedule_recovery(None)?;
        continue;
      }
      let read = match &mut self.socket {
        Some(wire) => {
          if let Some(rx) = &mut self.steering_rx {
            tokio::select! {biased;
              command=rx=>{
                self.steering_rx=None;
                if let Ok(text)=command {
                  let frame=self.steering.as_mut().unwrap().frame(&text)?;
                  wire.send_control(&frame).await?;
                }
                continue;
              }
              event=wire.next()=>event,
            }
          } else {
            wire.next().await
          }
        }
        None => match self.records.as_mut() {
          Some(records) => records.next().await,
          None => {
            // A dropped next() abandoned the in-flight resume POST. Do not send it again.
            self.done = true;
            self.observer.take();
            return Err(Error::Transport(crate::protocol::error::TransportFailure {
              retryable: false,
              message: "stream recovery was abandoned after submission".into(),
            }));
          }
        },
      };
      let next = match read {
        Ok(next) => next,
        Err(error) => {
          self.schedule_recovery(Some(error))?;
          continue;
        }
      };
      match next {
        Some(record) => {
          let (data, checkpoint, terminal) = if let Some(recovery) = &self.recovery {
            recovery.protocol.inspect(&record.data)?
          } else {
            (record.data, None, false)
          };
          let mut inspected = None;
          if let Some(steer) = &mut self.steering {
            let value: serde_json::Value =
              serde_json::from_str(&data).map_err(|_| steering::unknown())?;
            let decision = steer.inspect(&value)?;
            inspected = Some(value);
            match decision {
              Decision::Continue => {}
              Decision::Declined => {
                self.socket.take();
                self.done = true;
                return Ok(None);
              }
              Decision::Successor(id) => {
                self.automatic = Some(id);
                self.done = true;
                return Ok(None);
              }
              Decision::Supply(frame) => {
                self.socket.as_mut().unwrap().send_control(&frame).await?;
                continue;
              }
            }
          }
          if let Some(turn) = &self.turn
            && (turn.returned.lock().unwrap().is_none() || data.contains("\"store\""))
            && (data.contains("\"id\"")
              || data.contains("\"conversation_id\"")
              || data.contains("\"store\"")
              || data.contains("\\u"))
            && let Some(value) = inspected.or_else(|| serde_json::from_str(&data).ok())
          {
            turn.capture(&value, true);
          }
          let mut events = match self.decoder.feed(record.event.as_deref(), &data) {
            Ok(events) => events,
            Err(error) => {
              self.schedule_recovery(Some(error))?;
              continue;
            }
          };
          for event in &events {
            if let StreamEvent::Account(state) = event
              && let Some(observe) = &self.account_observer
            {
              observe(state);
            }
            if let Some(observer) = &self.observer {
              observer.observe(event);
            }
          }
          if let Some(recovery) = &mut self.recovery {
            recovery.terminal |= terminal;
            let mut initial_input = None;
            for event in &mut events {
              if let StreamEvent::Usage(usage) = event {
                recovery.usage = *usage;
                if recovery.initial_input.is_none() {
                  recovery.initial_input = usage.input_tokens;
                  initial_input = recovery.initial_input;
                }
                *usage =
                  crate::protocol::model_use::recovery::sum_usage(recovery.previous_usage, *usage);
              }
            }
            if let Some(tokens) = initial_input {
              events.push(StreamEvent::InputTokens { tokens });
            }
            if let Some(checkpoint) = checkpoint {
              recovery.token = Some(checkpoint.token);
              recovery.decoder = self.decoder.checkpoint();
              recovery.revision += 1;
              recovery.failures = 0;
              recovery.committed_usage = recovery.usage;
              recovery.continuation = checkpoint.continuation;
              events.push(StreamEvent::Checkpoint { revision: recovery.revision });
            }
          }
          if let Some(reason) = events.iter().find_map(|event| match event {
            StreamEvent::Stop(reason) => Some(reason),
            _ => None,
          }) {
            if let Some(steer) = &mut self.steering
              && steer.submitted
            {
              // Retain normalized item completions and real usage. The old
              // terminal isn't the end of the socket or the end of the run.
              steer.terminal(*reason);
              self.pending.extend(events);
              continue;
            }
            self.steering_rx = None;
            if let Some(mut wire) = self.socket.take()
              && *reason != crate::protocol::StopReason::MaxOutputLengthExceeded
            {
              wire.release();
            }
            self.done = true;
            self.observer.take();
          }
          self.pending.extend(events);
          if self.reading_head
            && self.steering.as_ref().is_some_and(|s| s.parent.is_some())
            && self.pending.is_empty()
          {
            return Ok(None);
          }
        }
        None => {
          if self.recovery.as_ref().is_some_and(|r| r.token.is_some() && !r.terminal) {
            self.schedule_recovery(None)?;
            continue;
          }
          let events = self.decoder.finish()?;
          self.observer.take();
          self.pending.extend(events);
          self.done = true;
        }
      }
    }
  }

  fn schedule_recovery(&mut self, error: Option<Error>) -> Result<(), Error> {
    let fallback =
      || Error::Malformed("stream recovery has no checkpoint or exhausted its budget".into());
    let Some(r) = &mut self.recovery else {
      return Err(error.unwrap_or_else(fallback));
    };
    if r.token.is_none()
      || r.decoder.is_none()
      || r.hops >= 32
      || r.failures >= r.policy.max_attempts.saturating_sub(1)
      || error.as_ref().is_some_and(|e| !r.protocol.permits(e))
    {
      return Err(error.unwrap_or_else(fallback));
    }
    let delay = if r.continuation {
      0
    } else {
      r.failures += 1;
      r.policy.calculate_backoff_ms(r.failures, error.as_ref().and_then(Error::get_retry_after_ms))
    };
    if !r.wait_budget.admit(delay) {
      return Err(error.unwrap_or_else(fallback));
    }
    self.observer.take();
    self.records.take();
    r.hops += 1;
    r.continuation = false;
    r.waiting = Some(tokio::time::Instant::now() + std::time::Duration::from_millis(delay));
    self.pending.push_back(StreamEvent::Rewind { revision: r.revision });
    self.pending.push_back(StreamEvent::Recovering { attempt: r.hops, delay_ms: delay });
    // Publish the checkpoint's usage after the rewind, including to call statistics.
    self.pending.push_back(StreamEvent::Usage(crate::protocol::model_use::recovery::sum_usage(
      r.previous_usage,
      r.committed_usage,
    )));
    Ok(())
  }

  async fn reopen(&mut self) -> Result<(), Error> {
    let r = self.recovery.as_mut().expect("scheduled recovery");
    let deadline = r.waiting.expect("scheduled wait");
    tokio::time::sleep_until(deadline).await;
    r.waiting = None;
    let call = r.protocol.resume(&r.original, r.token.as_deref().expect("checkpoint"))?;
    self.observer = r.observer.as_ref().map(|factory| factory(&r.model));
    let result = async {
      let mut reply = self.transport.execute_stream(&call).await?;
      if !reply.is_success() {
        let body = reply.read_error_body().await;
        return Err(
          crate::protocol::http_error::decode_error_reply(
            reply.get_status(),
            &body,
            |status, body| self.protocol.decode_http_error(status, body),
          )
          .with_retry_after(reply.get_retry_after_ms()),
        );
      }
      Ok(reply)
    }
    .await;
    match result {
      Ok(reply) => {
        if let Some(state) = super::account_reading(
          self.account_protocol,
          &self.account_observer,
          reply.get_headers(),
          None,
        )? {
          self.account_state = Some(state.clone());
          self.pending.push_back(StreamEvent::Account(state));
        }
        let framing = match self.protocol {
          ModelUseProtocol::BedrockConverse => crate::transport::Framing::AwsEventStream,
          _ => crate::transport::Framing::Sse,
        };
        self.records = Some(RecordStream::new(reply, framing));
        self.decoder =
          r.decoder.as_ref().and_then(StreamDecoder::checkpoint).expect("checkpoint decoder");
        r.previous_usage =
          crate::protocol::model_use::recovery::sum_usage(r.previous_usage, r.committed_usage);
        r.terminal = false;
        r.committed_usage = Default::default();
        r.usage = Default::default();
        Ok(())
      }
      Err(error) => self.schedule_recovery(Some(error)),
    }
  }

  /// Reads the first event ahead, to be handed over first. Until it is in hand the attempt has
  /// delivered nothing, so a failure here may still replace it.
  pub(super) async fn read_ahead(&mut self) -> Result<(), Error> {
    // response.created is enough to arm a native steer, including during
    // a long period of silent reasoning before the first visible delta.
    self.reading_head = true;
    let event = self.next().await?;
    self.reading_head = false;
    if let Some(event) = event {
      self.pending.push_front(event);
    }
    Ok(())
  }
}

impl<T: Transport + Send + Sync> ModelStream for EventStream<T> {
  fn create_accumulator(&self) -> StreamAccumulator {
    EventStream::create_accumulator(self)
  }
  async fn next(&mut self) -> Result<Option<StreamEvent>, Error> {
    EventStream::next(self).await
  }
  fn abort(self) {
    EventStream::abort(self);
  }
}
