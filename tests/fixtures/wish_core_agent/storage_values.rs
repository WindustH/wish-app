// The storage cases keep plain values.
impl crate::storage::StoredValue for u64 {
  const KIND: &'static str = "u64";
}
impl crate::storage::StoredValue for String {
  const KIND: &'static str = "alloc::string::String";
}
impl crate::storage::StoredValue for serde_json::Value {
  const KIND: &'static str = "serde_json::value::Value";
}
