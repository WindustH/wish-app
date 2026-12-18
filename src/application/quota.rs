//! One projection for explicit account reads and the readings already riding model traffic.
use crate::{
  protocol::account_state::AccountState,
  storage::management::{
    ManagementStore,
    quota::{Label, Reading},
  },
  utils::time::Timestamp,
};
use std::sync::Arc;
use tokio_util::task::TaskTracker;

fn number(text: &Option<String>) -> Option<f64> {
  text.as_ref()?.trim().parse::<f64>().ok().filter(|v| v.is_finite())
}
fn project(state: &AccountState) -> Vec<Reading> {
  if state.failure.is_some() {
    return vec![];
  }
  let mut readings = vec![];
  for q in &state.quotas {
    if q.unlimited == Some(true) {
      continue;
    }
    let remaining = number(&q.remaining);
    let percent = number(&q.used_percent).map(|used| 100. - used).or_else(|| {
      let limit = number(&q.limit).filter(|n| *n > 0.)?;
      let left = remaining.or_else(|| number(&q.used).map(|used| limit - used))?;
      Some(100. * (left / limit))
    });
    let (kind, unit, value) = if let Some(p) = percent {
      ("percent", "%", p.clamp(0., 100.))
    } else if let Some(r) = remaining {
      ("remaining", q.unit.as_str(), r)
    } else if q.reached == Some(true) {
      ("percent", "%", 0.)
    } else {
      continue;
    };
    // Preserve only a scalar window duration and unit, never the raw upstream object.
    let label = Label {
      protocol: format!("{:?}", state.protocol),
      name: q.name.clone(),
      unit: q.unit.clone(),
      duration: q.window.as_ref().and_then(|w| w["duration"].as_f64()),
      period: q.window.as_ref().and_then(|w| w["unit"].as_str()).map(str::to_owned),
    };
    readings.push(Reading {
      kind,
      meter: q.id.clone(),
      unit: unit.into(),
      label,
      value,
      resets_at: q.resets_at.clone(),
    });
  }
  for balance in &state.balances {
    let (id, value) = if let Some(amount) = number(&balance.available) {
      ("available", amount)
    } else if let Some(amount) = number(&balance.total) {
      ("total", amount)
    } else {
      continue;
    };
    let exponent = balance.minor_unit.unwrap_or(0);
    if exponent > 308 {
      continue;
    }
    readings.push(Reading {
      kind: "balance",
      meter: id.into(),
      unit: balance.currency.clone(),
      label: Label::default(),
      value: value / 10f64.powi(exponent as i32),
      resets_at: None,
    });
  }
  readings
}

pub(super) fn record(
  management: &Arc<ManagementStore>,
  provider: &str,
  account: &str,
  state: &AccountState,
) -> impl Future<Output = ()> + Send + 'static + use<> {
  let at = Timestamp::now().0 as i64;
  let readings = project(state);
  let source = if state.protocol.is_passive() { "reply" } else { "account" };
  let (management, provider, account) =
    (management.clone(), provider.to_owned(), account.to_owned());
  async move {
    if readings.is_empty() {
      return;
    }
    let result = crate::utils::blocking::io(move || {
      management.save_quota(&provider, &account, at, source, &readings)
    })
    .await;
    if !matches!(result, Ok(Ok(()))) {
      eprintln!("quota sample persistence failed: {result:?}");
    }
  }
}

pub(super) fn observer(
  management: Arc<ManagementStore>,
  tasks: TaskTracker,
  provider: String,
  account: String,
) -> crate::client::AccountObserver {
  Arc::new(move |state| {
    tasks.spawn(record(&management, &provider, &account, state));
  })
}
