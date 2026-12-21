//! Session cache ownership, per-ID admission and cold opening. Weak promotions
//! and eviction share a single lock; they cannot create a second state machine.
use super::App;
use crate::application::{
  error::{ApplicationError, blocking},
  session::{Descriptor, SessionSlot},
};
use crate::{session::Session, utils::keyed_lock::KeyedLocks};
use std::{
  collections::BTreeMap,
  sync::{Arc, Weak},
};
use tokio::sync::{Mutex, RwLock, RwLockReadGuard};

const SESSION_CACHE_LIMIT: usize = 32;
pub(super) const SESSION_IDLE_SECONDS: u64 = 5 * 60;

type Slots = BTreeMap<String, Arc<SessionSlot>>;
#[derive(Default)]
struct Entries {
  active: Slots,
  retired: BTreeMap<String, Weak<SessionSlot>>,
}
#[derive(Default)]
pub(in crate::application) struct SessionCache {
  state: RwLock<Entries>,
  opening: KeyedLocks<String, Mutex<()>>,
}
impl SessionCache {
  pub(in crate::application) async fn active(&self) -> RwLockReadGuard<'_, Slots> {
    RwLockReadGuard::map(self.state.read().await, |s| &s.active)
  }
  pub(super) async fn snapshot(&self) -> Vec<Arc<SessionSlot>> {
    self.active().await.values().cloned().collect()
  }
  pub(in crate::application) async fn insert(&self, slot: Arc<SessionSlot>) {
    let id = slot.get_descriptor().id;
    let mut state = self.state.write().await;
    state.retired.remove(&id);
    state.active.insert(id, slot);
  }
  pub(in crate::application) async fn remove(&self, id: &str) {
    let mut state = self.state.write().await;
    state.retired.remove(id);
    state.active.remove(id);
  }
  async fn promote(&self, id: &str) -> Option<Arc<SessionSlot>> {
    let mut state = self.state.write().await;
    if let Some(slot) = state.active.get(id) {
      return Some(slot.clone());
    }
    let slot = state.retired.remove(id)?.upgrade()?;
    state.active.insert(id.to_owned(), slot.clone());
    Some(slot)
  }
  /// Only releases cache ownership. Persisted history, resources and task captures stay intact.
  pub(in crate::application) async fn reap(&self, now: u64) {
    use std::sync::atomic::Ordering;
    let mut state = self.state.write().await;
    let Entries { active: sessions, retired } = &mut *state;
    retired.retain(|_, slot| slot.strong_count() > 0);
    let mut candidates: Vec<_> = sessions
      .iter()
      .filter(|(_, slot)| Arc::strong_count(slot) == 1 && slot.can_unload())
      .map(|(id, slot)| (slot.last_access.load(Ordering::Relaxed), id.clone()))
      .collect();
    candidates.sort_unstable();
    for (last_access, id) in candidates {
      if sessions.len() <= SESSION_CACHE_LIMIT
        && now.saturating_sub(last_access) < SESSION_IDLE_SECONDS
      {
        break;
      }
      if let Some(slot) = sessions.remove(&id) {
        retired.insert(id, Arc::downgrade(&slot));
        // Drop under cache admission: a new opener cannot race the old Session's owner release.
        drop(slot);
      }
    }
    retired.retain(|_, slot| slot.strong_count() > 0);
  }
}

impl App {
  /// An open session, opened from storage when it is not open yet.
  pub async fn get_session(
    self: &Arc<Self>,
    id: &str,
  ) -> Result<Arc<SessionSlot>, ApplicationError> {
    if let Some(slot) = self.sessions.active().await.get(id) {
      slot.require_live()?;
      slot
        .last_access
        .store(self.started.elapsed().as_secs(), std::sync::atomic::Ordering::Relaxed);
      return Ok(slot.clone());
    }
    let _opening = self.lock_session_open(id).await;
    self.open_session_locked(id).await
  }

  pub(in crate::application) async fn lock_session_open(
    &self,
    id: &str,
  ) -> tokio::sync::OwnedMutexGuard<()> {
    self.sessions.opening.get(id.to_owned()).lock_owned().await
  }
  pub(in crate::application) async fn cached_session(&self, id: &str) -> Option<Arc<SessionSlot>> {
    self.sessions.promote(id).await
  }

  pub(in crate::application) async fn open_session_locked(
    self: &Arc<Self>,
    id: &str,
  ) -> Result<Arc<SessionSlot>, ApplicationError> {
    if let Some(slot) = self.cached_session(id).await {
      slot.require_live()?;
      slot
        .last_access
        .store(self.started.elapsed().as_secs(), std::sync::atomic::Ordering::Relaxed);
      return Ok(slot);
    }
    self.lifecycle.require_open()?;
    let storage = self.storage.clone();
    let management = self.management.clone();
    let id = id.to_owned();
    let (descriptor, session) = blocking(move || {
      let value = management.read(&id)?;
      let descriptor =
        serde_json::from_value(value["session"].clone()).map_err(ApplicationError::internal)?;
      let session = Session::load(storage, &id)?;
      Ok((descriptor, session))
    })
    .await?;
    let slot = self.open_slot(descriptor, session, None).await?;
    self.sessions.insert(slot.clone()).await;
    Ok(slot)
  }
  /// Opens a slot for a session and installs the tools its switches give it, then saves its index
  /// record.
  pub(in crate::application) async fn open_slot(
    self: &Arc<Self>,
    descriptor: Descriptor,
    session: Session,
    initial_folder: Option<&str>,
  ) -> Result<Arc<SessionSlot>, ApplicationError> {
    let mut descriptor = descriptor;
    let recovered = descriptor.restore_settings_commit(session.settings_commit());
    let slot = SessionSlot::open(self, descriptor, session).await?;
    {
      let mut session = slot.session.lock().await;
      if session.get_state().is_stable() {
        let current = session.get_config().clone();
        let config = slot.configure_tools(current.clone())?;
        let mut target = current;
        target.tools.clear();
        session.refresh_deferred_catalog(
          slot.configure_tools(target)?.tools,
          crate::application::instructions::agent_instructions(slot.get_descriptor().tools),
        )?;
        crate::application::instructions::persist_agent_instructions(
          &mut session,
          config,
          slot.get_descriptor().tools,
        )?;
        slot.refresh_status(&session);
      }
    }
    if let Err(error) = slot.persist_index_in(initial_folder) {
      if !recovered || initial_folder.is_some() {
        return Err(error);
      }
      // Even if the catalog is still not writable after a restart, the detail and mutation
      // paths on this owner must honor the durable revision and descriptor from the engine.
      eprintln!("replaying committed session settings: {error}");
    }
    Ok(slot)
  }
}
