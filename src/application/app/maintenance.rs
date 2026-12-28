//! Periodic repair and reclamation. Pin slots briefly without holding cache
//! admission while waiting for a browser or a storage operation.
use super::{App, sessions::SESSION_IDLE_SECONDS};
use crate::application::{archives, chat_run_projection, resource_preview};
use std::{
  sync::{Arc, atomic::Ordering},
  time::{Duration, Instant},
};

pub(super) async fn run(app: Arc<App>) {
  let mut reclaimed_at = Instant::now();
  let mut last_active = 0;
  loop {
    tokio::select! {
      _ = app.lifecycle.stop.cancelled() => return,
      _ = tokio::time::sleep(Duration::from_secs(5)) => {},
    }
    app.mcp.reap();
    // Take the hint before repair so a racing commit always schedules
    // another pass. Startup always replays the durable journal regardless.
    if app.projection_pending.swap(false, Ordering::AcqRel)
      && let Err(error) = chat_run_projection::repair(&app).await
    {
      app.projection_pending.store(true, Ordering::Release);
      eprintln!("chat run projection repair: {error}");
    }
    app.sessions.reap(app.started.elapsed().as_secs()).await;
    if reclaimed_at.elapsed() >= Duration::from_secs(60) {
      reclaimed_at = Instant::now();
      reclaim(&app, &mut last_active).await;
    }
  }
}

async fn reclaim(app: &Arc<App>, last_active: &mut u64) {
  app.previews.reap().await;
  if let Err(error) = archives::reap_restores(app).await {
    eprintln!("archive restore cleanup: {error}");
  }
  if let Err(error) = archives::expire(app, crate::utils::time::Timestamp::now().0).await {
    eprintln!("export cleanup: {error}");
  }
  let slots = app.sessions.snapshot().await;
  futures_util::future::join_all(slots.iter().map(|slot| slot.tools.browser.reap_idle())).await;
  drop(slots);
  resource_preview::reap().await;
  let now = app.started.elapsed().as_secs();
  let slots = app.sessions.snapshot().await;
  let idle = slots.iter().all(|slot| !slot.get_status().status.running);
  if !idle {
    *last_active = now;
  } else if let Some(access) =
    slots.iter().map(|slot| slot.last_access.load(Ordering::Relaxed)).max()
  {
    *last_active = (*last_active).max(access);
  }
  let drop_cache = idle && now.saturating_sub(*last_active) >= SESSION_IDLE_SECONDS;
  let storage = app.storage.clone();
  if let Err(error) = crate::utils::blocking::io(move || {
    crate::utils::model_image::reap();
    if drop_cache && let Err(error) = storage.clear_cache() {
      eprintln!("storage cache cleanup: {error}");
    }
    if idle {
      crate::utils::memory::release_unused();
    }
  })
  .await
  {
    eprintln!("memory cleanup worker: {error}");
  }
}
