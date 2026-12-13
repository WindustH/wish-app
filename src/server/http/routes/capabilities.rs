use super::*;

pub(super) fn operator() -> Router<Arc<App>> {
  Router::new()
    .route("/fetch/providers", get(search::fetch_list))
    .route("/fetch/providers/{id}/check", post(search::fetch_check))
    .route("/image-generation", get(search::images))
    .route("/search/providers", get(search::list))
    .route("/search/providers/{id}/check", post(search::check))
    .route("/mcp/servers", get(mcp::list))
    .route("/skills", get(skills::list))
    .route("/skills/{name}", get(skills::show))
    .route("/mcp/servers/{id}/check", post(mcp::check))
}

pub(super) fn scoped() -> Router<Arc<App>> {
  Router::new()
    .route(
      "/sessions/{id}/commands/{name}",
      get(tool_commands::describe).post(tool_commands::execute),
    )
    .route("/sessions/{id}/mcp/servers", get(mcp::servers))
    .route("/sessions/{id}/mcp/tool", get(mcp::tool))
    .route("/sessions/{id}/mcp/call", post(mcp::call))
    .route("/sessions/{id}/skills", get(skills::session_list))
    .route("/sessions/{id}/skills/{name}", get(skills::session_show))
    .route("/sessions/{id}/peers", get(peers::list).post(peers::create))
    .route(
      "/sessions/{id}/peers/{target}",
      get(peers::show).patch(peers::configure).delete(peers::delete),
    )
    .route("/sessions/{id}/peers/{target}/send", post(peers::send))
    .route("/sessions/{id}/peers/{target}/parent", post(peers::set_parent))
    .route("/sessions/{id}/peers/{target}/archive", post(peers::archive))
}
