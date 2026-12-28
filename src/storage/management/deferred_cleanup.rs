//! Resource names left behind by a history-only sweep. No message bodies.
use super::{ManagementStore, RepositoryError};
use rusqlite::params;
use std::collections::HashSet;
impl ManagementStore {
  pub(crate) fn defer_cleanup(
    &self,
    owner: &str,
    names: &HashSet<String>,
    cutoff: u64,
  ) -> Result<(), RepositoryError> {
    let mut db = self.lock()?;
    let tx = db.transaction()?;
    {
      let mut save=tx.prepare("INSERT INTO deferred_cleanup VALUES(?1,?2,?3) ON CONFLICT(session,name) DO UPDATE SET cutoff=max(cutoff,excluded.cutoff)")?;
      for name in names {
        if crate::utils::resource_id::is_execution_id(name)
          || crate::storage::resource_schema::is_resource_id(name)
        {
          save.execute(params![owner, name, cutoff.min(i64::MAX as u64) as i64])?;
        }
      }
    }
    tx.commit()?;
    Ok(())
  }
  pub(crate) fn deferred_cleanup(
    &self,
    owner: &str,
    before: Option<u64>,
  ) -> Result<HashSet<String>, RepositoryError> {
    let db = self.lock()?;
    let mut query =
      db.prepare("SELECT name FROM deferred_cleanup WHERE session=?1 AND cutoff<=?2")?;
    Ok(
      query
        .query_map(params![owner, before.unwrap_or(u64::MAX).min(i64::MAX as u64) as i64], |row| {
          row.get(0)
        })?
        .collect::<Result<_, _>>()?,
    )
  }
  pub(crate) fn finish_cleanup<'a>(
    &self,
    owner: &str,
    names: impl Iterator<Item = &'a str>,
  ) -> Result<(), RepositoryError> {
    let mut db = self.lock()?;
    let tx = db.transaction()?;
    for name in names {
      tx.execute(
        "DELETE FROM deferred_cleanup WHERE session=?1 AND name=?2",
        params![owner, name],
      )?;
    }
    tx.commit()?;
    Ok(())
  }
}
