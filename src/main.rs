//! Wish's protocol, session engine and HTTP application in one executable.

mod application;
mod client;
mod executor;
mod extension_host;
mod extensions;
mod mcp;
mod migration;
mod protocol;
mod server;
mod session;
mod storage;
mod task;
mod tool;
mod transport;
mod utils;

fn main() -> Result<(), Box<dyn std::error::Error>> {
  #[cfg(all(target_os = "linux", any(target_arch = "x86_64", target_arch = "aarch64")))]
  if std::env::args_os().nth(1).is_some_and(|arg| arg == "--filter-worker") {
    return application::script::worker::filters();
  }
  #[cfg(all(target_os = "linux", any(target_arch = "x86_64", target_arch = "aarch64")))]
  if std::env::args_os().nth(1).is_some_and(|arg| arg == "--script-worker") {
    return application::script::worker::run();
  }
  if std::env::args_os().nth(1).is_some_and(|arg| arg == "--blob-worker") {
    return application::blob_preview::worker::run();
  }
  utils::memory::configure();
  let workers = std::thread::available_parallelism().map_or(4, |count| count.get().clamp(2, 8));
  tokio::runtime::Builder::new_multi_thread()
    .worker_threads(workers)
    .enable_all()
    .build()?
    .block_on(server::run())
}

mod capability;
