use super::*;

pub(super) fn operator() -> Router<Arc<App>> {
  Router::new()
    .route("/events", get(status::events))
    .route("/sessions", get(sessions::list).post(sessions::create))
    .route(
      "/sessions/{id}",
      get(sessions::get).patch(manage::update_session).delete(manage::delete_session),
    )
    .route("/sessions/{id}/generate-name", post(naming::generate))
    .route("/sessions/{id}/fork", post(manage::fork))
    .route("/sessions/{id}/context/clear", post(manage::clear_context))
    .route("/sessions/{id}/context/inspect", get(sessions::inspect_context))
    .route("/sessions/{id}/messages", post(sessions::enqueue))
    .route("/sessions/{id}/input", post(content::input))
    .route("/sessions/{id}/queue/{entry}", delete(manage::cancel_input).patch(manage::move_input))
    .route("/sessions/{id}/elicit", post(sessions::elicit))
    .route("/sessions/{id}/answer", post(sessions::answer))
    .route("/sessions/{id}/ask", post(ask::ask))
    .route("/sessions/{id}/run", post(sessions::run))
    .route("/sessions/{id}/runs/current", get(sessions::current_run))
    .route("/sessions/{id}/interrupt", post(sessions::interrupt))
    .route("/sessions/{id}/compact", post(sessions::compact))
    .route("/sessions/{id}/events", get(sessions::events))
    .route("/sessions/{id}/entries", get(sessions::entries))
    .route("/sessions/{id}/entries/{entry}", get(sessions::entry_detail))
    .route("/sessions/{id}/queue", get(sessions::queue))
    .route("/sessions/{id}/generations", get(sessions::generations))
    .route("/sessions/{id}/generations/{generation}", get(sessions::generation_detail))
    .route("/sessions/{id}/generations/{generation}/entries", get(sessions::generation_entries))
    .route("/sessions/{id}/generations/{generation}/structure", get(sessions::generation_structure))
    .route("/sessions/{id}/calls", get(sessions::calls))
    .route("/sessions/{id}/history", get(history::timeline))
    .route("/sessions/{id}/history/query", post(history::query))
    .route("/sessions/{id}/history/replies", post(history::replies))
    .route("/sessions/{id}/history/{sequence}", get(history::read))
}
