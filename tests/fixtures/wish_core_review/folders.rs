use crate::storage::management::{FolderRecord, ManagementStore, archives::PendingRelease};
use serde_json::json;

pub(super) fn run(root: std::path::PathBuf) {
    let path = root.join("management.sqlite");
    let store = ManagementStore::open(&path).unwrap();
    let folder = FolderRecord {id:"root".into(), name:"Root".into(), parent:None, pinned:false, created_at:1};
    store.create_folder(&folder).unwrap();
    for id in ["a","b"] {
        store.save(&json!({"session":{"id":id,"updated_at":1}})).unwrap();
    }
    store.review_relationship_snapshot();
    store.place(&["a".into()], Some("root")).unwrap();
    let snapshot = store.folder_tree("root").unwrap();
    let journal = PendingRelease {has_workspace:false, temp_dir:None, archive_id:Some("archive".into())};
    store.place(&["b".into()], Some("root")).unwrap();
    assert!(store.release_folder(&snapshot, &[("a",&journal)], None).is_err());
    let latest = store.folder_tree("root").unwrap();
    assert_ne!(snapshot.revision().unwrap(),latest.revision().unwrap());
    // Simulate a disk/index error on the second journal after the first row was removed.
    let db = rusqlite::Connection::open(path).unwrap();
    db.execute_batch("CREATE TRIGGER refuse_second BEFORE INSERT ON session_releases WHEN NEW.id='b' BEGIN SELECT RAISE(ABORT, 'fixture'); END;").unwrap();
    let manifest = json!({"archive_id":"archive","kind":"folder","name":"Root","archived_at":1,"archive_bytes":1});
    let releases = [("a",&journal),("b",&journal)];
    assert!(store.release_folder(&latest, &releases, Some(&manifest)).is_err());
    assert_eq!(store.folder_tree("root").unwrap().revision().unwrap(), latest.revision().unwrap());
    assert!(store.pending_deletes().unwrap().is_empty());
    assert!(store.package("archive",false,0).is_err());
    db.execute_batch("DROP TRIGGER refuse_second").unwrap();
    store.release_folder(&latest, &releases, Some(&manifest)).unwrap();
    assert!(store.folder_tree("root").is_err());
    assert_eq!(store.pending_deletes().unwrap().len(),2);
    let enabled = cfg!(any(target_os = "linux", target_os = "macos"));
    let pending = json!({"can_preview":false,"reason_code":if enabled {"archive.release_pending"} else {"archive.restore_not_supported"}});
    let ready = json!({"can_preview":enabled,"reason_code":(!enabled).then_some("archive.restore_not_supported")});
    let check = |capability| {
        let mut detail = store.package("archive",false,0).unwrap();
        assert_eq!(detail.as_object_mut().unwrap().remove("restore").unwrap(), capability);
        assert_eq!(detail, manifest);
    };
    check(pending.clone());
    store.finish_delete("a").unwrap();
    check(pending);
    store.finish_delete("b").unwrap();
    check(ready);
}
