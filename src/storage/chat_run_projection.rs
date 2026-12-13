//! Wish's receipt policy. Preserve the journal payload shape across upgrades.
use crate::storage::{RunProjection, Storage, StorageError};
use serde::{Deserialize, Serialize};
use wish_core::storage::{ChatRunOutcome, LastRun};

#[derive(Clone, Copy, Debug, Eq, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct UnseenCompletion {
  pub sequence: u64,
  pub token: uuid::Uuid,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Deserialize, Serialize)]
pub struct ChatRunProjection {
  pub run: LastRun,
  pub unseen: Option<UnseenCompletion>,
}
impl ChatRunProjection {
  pub fn new(run: LastRun) -> Self {
    let unseen = (run.outcome == ChatRunOutcome::Completed)
      .then(|| UnseenCompletion { sequence: run.sequence, token: uuid::Uuid::new_v4() });
    Self { run, unseen }
  }

  pub fn see(
    storage: &Storage,
    key: String,
    mark: UnseenCompletion,
  ) -> Result<Option<Self>, StorageError> {
    storage.update_run_projection(key, move |projection: &mut Self| {
      if projection.unseen != Some(mark) {
        return false;
      }
      projection.unseen = None;
      true
    })
  }
}
impl RunProjection for ChatRunProjection {
  fn revision(&self) -> (u64, Option<String>) {
    (self.run.sequence, self.unseen.map(|mark| mark.token.to_string()))
  }
}
