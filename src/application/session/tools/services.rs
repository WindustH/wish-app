//! Live extension backends. Resolve settings at use time, not when caching the prompt.
use super::{Capability, SessionSlot};
use crate::tool::web_search::SearchBackend;
use std::sync::{Arc, Weak};
/// Searches with the application's search providers as they stand at the moment of the search.
pub(super) fn search_backend(slot: Weak<SessionSlot>) -> SearchBackend {
  Arc::new(move |query, provider| {
    let owner = slot.upgrade();
    let app = owner.as_ref().and_then(|slot| slot.app.upgrade());
    let observer = owner.map(|slot| slot.retry_observer());
    Box::pin(async move {
      let app = app.ok_or_else(|| vec!["the server is shutting down".to_owned()])?;
      let found = app
        .search
        .search(&app.get_service_accounts(), &query, observer, provider.as_deref())
        .await?;
      Ok(found)
    })
  })
}
pub(super) fn make_fetch(
  slot: Weak<SessionSlot>,
  session_id: &str,
  directory: std::path::PathBuf,
) -> crate::application::fetch::reader::PageReader {
  let conversation = session_id.to_owned();
  crate::application::fetch::reader::PageReader::new(
    Arc::new(move |url, refresh, provider| {
      let owner = slot.upgrade();
      let app = owner.as_ref().and_then(|s| s.app.upgrade());
      let observer = owner.map(|s| s.retry_observer());
      let conversation = conversation.clone();
      Box::pin(async move {
        let app = app.ok_or("server is shutting down")?;
        let accounts = app.get_service_accounts();
        app
          .fetch
          .fetch(&url, refresh, &conversation, &accounts, observer, provider.as_deref())
          .await
      })
    }),
    directory,
  )
}

pub(super) fn make_image_generate(slot: Weak<SessionSlot>) -> crate::tool::image_generate::Backend {
  Arc::new(move |request| {
    let owner = slot.upgrade();
    Box::pin(async move {
      let owner = owner.ok_or("session is closed")?;
      let app = owner.app.upgrade().ok_or("server is shutting down")?;
      let owner_id = owner.get_descriptor().id;
      app
        .images
        .generate(
          &request,
          &app.get_service_accounts(),
          &app.management,
          &owner_id,
          &owner.resource_dir,
        )
        .await
    })
  })
}

/// Read current service state on each discovery call; never embed credentials or
/// mutable provider lists in cached model tool definitions.
pub(super) fn listing(
  slot: &Weak<SessionSlot>,
  capability: Capability,
) -> Result<crate::tool::providers::Catalog, String> {
  let owner = slot.upgrade().ok_or("session is closed")?;
  let app = owner.app.upgrade().ok_or("server is shutting down")?;
  let accounts = app.get_service_accounts();
  match capability {
    Capability::WebSearch => Ok(app.search.provider_catalog(&accounts)),
    Capability::WebFetch => Ok(app.fetch.provider_catalog(&accounts)),
    Capability::ImageGenerate => Ok(app.images.provider_catalog(&accounts)),
    Capability::AudioGenerate => {
      Ok(crate::application::sound::catalog(&app, &owner.get_descriptor().provider))
    }
    _ => Err("tool does not support provider discovery".into()),
  }
}
