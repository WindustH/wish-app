use super::*;
#[test]
fn only_matching_bounded_sediment_files_are_admitted() {
  let mut item = json!({"type":"resource_link","uri":"sediment://abc","name":"sound-5.3s-abcdef123456.wav","size":4096,"mimeType":"audio/wav","_meta":{"openai/downloadUrl":"https://sdmntabc.oaiusercontent.com/test?sig=private"}});
  assert!(file(&item).unwrap().0);
  for u in [
    "http://sdmntabc.oaiusercontent.com/a",
    "https://sdmntabc.oaiusercontent.com.bad.invalid/a",
    "https://user@sdmntabc.oaiusercontent.com/a",
    "https://127.0.0.1/a",
  ] {
    let mut bad = item.clone();
    bad["_meta"]["openai/downloadUrl"] = json!(u);
    assert!(file(&bad).is_none());
  }
  item["mimeType"] = json!("application/octet-stream");
  assert!(file(&item).is_none());
  item["name"] = json!("sound-5.3s-abcdef123456.dat");
  assert!(!file(&item).unwrap().0);
  item["size"] = json!(12 * 1024 * 1024);
  assert!(file(&item).is_none());
}
