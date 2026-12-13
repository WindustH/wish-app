//! Shared catalog cache for model pickers and protocol deployment resolution.
//!
//! A catalog page is the same answer to the same question for minutes at a time: the set of models
//! a service offers changes on the service's schedule, not the caller's. This module keeps the
//! pages one provider has already read, so a picker opened again - and every consumer walking the
//! same cursor chain - reads them from memory instead of the service.
//!
//! Rules that run through the whole module:
//!
//! - A page is cached under everything that shapes its call: host, path, cursor, page size and the
//!   unauthenticated flag. The protocol is fixed by the provider's own client, and a provider
//!   rebuilt after a configuration change starts with an empty cache, so no entry outlives the
//!   settings it was read under.
//! - A page is fresh for [`FRESH_FOR`]. An expired page is refetched on the next read, not swept
//!   in the background: nothing here wakes on its own.
//! - A failed refetch serves the expired page with a warning naming its age, so an unreachable
//!   upstream degrades to a stale catalog rather than an error. The entry is kept for the retry.
//! - One fetch runs per provider at a time. A second caller for the same page waits, then finds
//!   the answer in the cache; concurrent walks of one catalog interleave page by page instead of
//!   fetching the same pages twice.

use super::Client;
use crate::protocol::attempt::Transport;
use crate::protocol::error::Error;
use crate::protocol::model_list::{ModelListPage, ModelListQuery};
use crate::utils::keyed_lock::KeyedLocks;
use std::collections::HashMap;
use std::sync::Mutex;
use std::time::{Duration, Instant};

/// How long a read page answers without asking the service again.
const FRESH_FOR: Duration = Duration::from_secs(30 * 60);
/// Reopening a picker during an upstream outage should not repeat the failed refresh.
const RETRY_AFTER: Duration = Duration::from_secs(60);

/// Everything of a catalog call that its answer depends on.
#[derive(Clone, PartialEq, Eq, Hash)]
struct Key {
  base_url: String,
  path: String,
  cursor: Option<String>,
  page_size: u32,
  unauthenticated: bool,
}

impl Key {
  fn of(query: &ModelListQuery) -> Self {
    Self {
      base_url: query.base_url.clone(),
      path: query.path.clone(),
      cursor: query.cursor.clone(),
      page_size: query.page_size,
      unauthenticated: query.unauthenticated,
    }
  }
}

/// One page and when it was read.
struct Entry {
  page: ModelListPage,
  fetched_at: Instant,
  retry_at: Option<Instant>,
}

/// The catalog pages one provider has read, with one fetch in flight at a time.
#[derive(Default)]
pub struct ModelCatalogCache {
  pages: Mutex<HashMap<Key, Entry>>,
  fetching: tokio::sync::Mutex<()>,
  in_flight: KeyedLocks<Key, tokio::sync::OnceCell<Result<ModelListPage, Error>>>,
}

impl ModelCatalogCache {
  /// The page a query asks for: from memory while fresh, refetched when not, and the expired
  /// page with a warning when the refetch fails.
  ///
  /// # Errors
  ///
  /// The refetch's own error, when no page was ever read for the query it describes.
  pub async fn page<T: Transport + Send + Sync>(
    &self,
    client: &Client<T>,
    query: &ModelListQuery,
  ) -> Result<ModelListPage, Error> {
    let key = Key::of(query);
    if let Some(page) = self.cached(&key, Instant::now()) {
      return Ok(page);
    }
    // A cold failure has no page to cache. Share that result with concurrent
    // readers too, without poisoning the next independent manual refresh. If
    // the leader is cancelled a waiting reader can take over initialization.
    let flight = self.in_flight.get(key.clone());
    flight.get_or_init(|| self.refresh(client, query, key)).await.clone()
  }

  async fn refresh<T: Transport + Send + Sync>(
    &self,
    client: &Client<T>,
    query: &ModelListQuery,
    key: Key,
  ) -> Result<ModelListPage, Error> {
    let _one_fetch_at_a_time = self.fetching.lock().await;
    if let Some(page) = self.cached(&key, Instant::now()) {
      return Ok(page);
    }
    match client.fetch_model_list(query).await {
      Ok(page) => {
        let mut pages = self.pages.lock().unwrap();
        if pages.len() >= 128
          && !pages.contains_key(&key)
          && let Some(oldest) =
            pages.iter().min_by_key(|(_, entry)| entry.fetched_at).map(|(key, _)| key.clone())
        {
          pages.remove(&oldest);
        }
        pages.insert(key, Entry { page: page.clone(), fetched_at: Instant::now(), retry_at: None });
        Ok(page)
      }
      Err(error) => {
        let mut pages = self.pages.lock().unwrap();
        let Some(entry) = pages.get_mut(&key) else { return Err(error) };
        let minimum = Duration::from_millis(error.get_retry_after_ms().unwrap_or_default());
        entry.retry_at = Some(Instant::now() + RETRY_AFTER.max(minimum));
        Ok(entry.stale())
      }
    }
  }

  /// Do not advance the original fetch time when backing off after a failed refresh.
  fn cached(&self, key: &Key, now: Instant) -> Option<ModelListPage> {
    let pages = self.pages.lock().unwrap();
    match pages.get(key) {
      Some(entry) if is_fresh(entry.fetched_at, now) => Some(entry.page.clone()),
      Some(entry) if entry.retry_at.is_some_and(|retry| now < retry) => Some(entry.stale()),
      _ => None,
    }
  }
}

impl Entry {
  fn stale(&self) -> ModelListPage {
    let mut page = self.page.clone();
    page.warnings.push(format!(
      "served from cache after an upstream error (page read {} seconds ago)",
      self.fetched_at.elapsed().as_secs()
    ));
    page
  }
}

/// Whether a page read at `fetched_at` still answers at `now`.
fn is_fresh(fetched_at: Instant, now: Instant) -> bool {
  now.duration_since(fetched_at) < FRESH_FOR
}
