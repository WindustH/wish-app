// Appended to the fixture's management module, never the production binary.
impl ManagementStore {
  pub(crate) fn review_relationship_snapshot(&self) {
    use std::{sync::mpsc, time::Duration};
    let (send, receive) = mpsc::channel();
    std::thread::scope(|scope| {
      let mut db = self.lock().unwrap();
      let tx = db.transaction().unwrap();
      tx.execute("UPDATE sessions SET parent_id='a' WHERE id='b'", []).unwrap();
      scope.spawn(move || send.send(self.relationship_info("b").unwrap().parent_id).unwrap());
      let before = receive.recv_timeout(Duration::from_secs(2));
      tx.commit().unwrap();
      drop(db);
      assert_eq!(before.expect("an independent detail read waited for the writer"), None);
    });
    assert_eq!(self.relationship_info("b").unwrap().parent_id.as_deref(), Some("a"));
    self.lock().unwrap().execute("UPDATE sessions SET parent_id=NULL WHERE id='b'", []).unwrap();
  }
}
