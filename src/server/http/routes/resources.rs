use super::*;

pub(super) fn operator() -> Router<Arc<App>> {
  Router::new()
    .route("/shells", get(config::shells))
    .route("/directories", get(directories::list))
    .route("/session-drafts/{id}/resources", post(content::upload_draft))
    .route("/sessions/{id}/environment", get(sessions::environment))
    .route("/sessions/{id}/websites", post(website::create))
    .route(
      "/sessions/{id}/resources/{resource}/website",
      post(website::open).layer(axum::extract::DefaultBodyLimit::max(64 * 1024)),
    )
    .route("/sessions/{id}/resources/{resource}/website/{label}", delete(website::close))
    .route("/sessions/{id}/resources/link", post(content::link))
    .route("/sessions/{id}/resources", get(content::list).post(content::upload))
    .route("/sessions/{id}/library/folders", post(content::create_folder))
    .route("/sessions/{id}/library/link", post(library::link_path))
    .route("/sessions/{id}/library/folders/link", post(library::link))
    .route(
      "/sessions/{id}/library/folders/{folder}/children",
      get(library::browse).patch(library::rename_child),
    )
    .route("/sessions/{id}/library/folders/{folder}/open", post(library::open_child))
    .route("/sessions/{id}/library/bookmarks", get(library::bookmarks).post(library::add_bookmark))
    .route(
      "/sessions/{id}/library/bookmarks/{bookmark}",
      patch(library::rename_bookmark).delete(library::delete_bookmark),
    )
    .route(
      "/sessions/{id}/library/folders/{folder}",
      patch(content::rename_folder).delete(content::delete_folder),
    )
    .route("/sessions/{id}/library/move", post(content::move_library_items))
    .route("/sessions/{id}/library/batch", post(content::batch_library))
    .route("/sessions/{id}/library/cleanup", post(content::cleanup_library))
    .route("/sessions/{id}/resources/{resource}", get(content::download).delete(content::delete))
    .route("/sessions/{id}/resources/{resource}/meta", get(content::metadata))
    .route("/sessions/{id}/resources/{resource}/library", patch(content::update_library))
    .route("/sessions/{id}/resources/{resource}/image", get(image_preview::preview))
    .route("/sessions/{id}/resources/{resource}/pdf", get(pdf_preview::info))
    .route("/sessions/{id}/resources/{resource}/pdf/page", get(pdf_preview::page))
    .route("/sessions/{id}/resources/{resource}/playback", post(media_grant::grant))
    .route("/sessions/{id}/tasks/background-shell", post(tasks::background_foreground))
    .route("/sessions/{id}/terminal", post(terminal::request))
    .route("/sessions/{id}/terminal/connect", post(terminal::ticket))
    .route("/sessions/{id}/browser/connect", post(browser::ticket))
    .route("/sessions/{id}/tasks", get(tasks::list).post(tasks::user))
    .route("/sessions/{id}/cwd", put(sessions::set_working_directory))
    .route("/sessions/{id}/shell", put(sessions::set_shell))
}

pub(super) fn sockets() -> Router<Arc<App>> {
  Router::new()
    .route("/sessions/{id}/terminal/socket", get(terminal::upgrade))
    .route("/sessions/{id}/browser/socket", get(browser::upgrade))
}

pub(super) fn scoped() -> Router<Arc<App>> {
  Router::new().route("/sessions/{id}/task", post(tasks::session))
}
