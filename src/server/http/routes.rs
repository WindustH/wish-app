//! Ownership and authentication are independent: only operator routes inherit the contract gate.
//! Mixed mutations, session bridges and single-use socket tickets authenticate in their adapters.
use super::*;
mod capabilities;
mod management;
mod models;
mod resources;
mod runtime;

pub(super) fn api(app: &Arc<App>) -> Router<Arc<App>> {
  let operator = Router::new()
    .merge(runtime::operator())
    .merge(models::operator())
    .merge(resources::operator())
    .merge(capabilities::operator())
    .merge(management::operator())
    .route_layer(middleware::from_fn_with_state(app.clone(), api_contract::gate));
  operator
    .merge(resources::sockets())
    .merge(resources::scoped())
    .merge(capabilities::scoped())
    .merge(management::mixed())
}
