//! The application adds its desktop Google sign-in flow to the wire contracts.
pub use wish_core::protocol::*;
pub mod endpoint {
  pub use wish_core::protocol::endpoint::*;
  pub mod google_oauth;
}
