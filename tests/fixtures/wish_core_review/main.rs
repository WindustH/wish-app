// Application-private cases are included into copied source by the Python harness.
fn main() {
  let mut arguments = std::env::args().skip(1);
  let case = arguments.next().unwrap();
  let directory = std::path::PathBuf::from(arguments.next().unwrap());
  tokio::runtime::Builder::new_current_thread()
    .enable_all()
    .build()
    .unwrap()
    .block_on(async {
      crate::application::review_fixture(&case, directory).await;
    });
}
