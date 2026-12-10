//! Extract user attachment entries from message metadata, excluding temporary reply crops.
use crate::storage::blobs::{is_blob_id, library::Entry};
use serde_json::Value;
use std::collections::{BTreeMap, HashSet};

pub(crate) fn attachments(metadata: &Value) -> BTreeMap<String, Entry> {
  let crops: HashSet<&str> = metadata["references"]
    .as_array()
    .into_iter()
    .chain(metadata["custom"]["reply_references"].as_array())
    .flatten()
    .filter(|reference| reference["region"].is_object())
    .filter_map(|reference| reference["imageId"].as_str())
    .collect();
  metadata["attachments"]
    .as_array()
    .into_iter()
    .flatten()
    .filter_map(|attachment| {
      let id = attachment["id"].as_str().filter(|id| is_blob_id(id) && !crops.contains(id))?;
      Some((
        id.into(),
        Entry {
          visible: true,
          pinned: false,
          name: attachment["name"].as_str().map(String::from),
          ..Default::default()
        },
      ))
    })
    .collect()
}
