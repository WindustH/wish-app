//! Private, bounded session scratch state. Not part of a session descriptor, fork or export.
use super::{ManagementStore, RepositoryError};
use rusqlite::{OptionalExtension, params};

impl ManagementStore {
  pub(crate) fn context_state(&self, session: &str) -> Result<(i64, String), RepositoryError> {
    let db = self.lock()?;
    Ok(
      db.query_row("SELECT revision,body FROM context_state WHERE session=?1", [session], |row| {
        Ok((row.get(0)?, row.get(1)?))
      })
      .optional()?
      .unwrap_or_default(),
    )
  }
  pub(crate) fn save_context_state(
    &self,
    session: &str,
    version: i64,
    body: &str,
  ) -> Result<bool, RepositoryError> {
    let db = self.lock()?;
    // A writer must still own the observed version; never resurrect a deleted session.
    let changed = if version == 0 {
      db.execute("INSERT OR IGNORE INTO context_state(session,revision,body) SELECT id,1,?2 FROM sessions WHERE id=?1",params![session,body])?
    } else {
      db.execute(
        "UPDATE context_state SET body=?3,revision=revision+1 WHERE session=?1 AND revision=?2",
        params![session, version, body],
      )?
    };
    Ok(changed == 1)
  }
}
