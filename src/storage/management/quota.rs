//! Account gauges live independently of session calls. No raw responses or diagnostics.
use super::{ManagementStore, RepositoryError};
use rusqlite::params;
use serde::{Deserialize, Serialize};

pub(crate) const SCHEMA: &str = "
  CREATE TABLE IF NOT EXISTS quota_samples(
    provider TEXT NOT NULL, account TEXT NOT NULL, kind TEXT NOT NULL, meter TEXT NOT NULL,
    unit TEXT NOT NULL, at_ms INTEGER NOT NULL, value REAL NOT NULL, label TEXT NOT NULL,
    resets_at TEXT, source TEXT NOT NULL,
    PRIMARY KEY(provider,account,kind,meter,unit,at_ms)) WITHOUT ROWID;
  CREATE INDEX IF NOT EXISTS quota_time ON quota_samples(at_ms);
";
#[derive(Default, Serialize, Deserialize)]
pub(crate) struct Label {
  pub protocol: String,
  pub name: Option<String>,
  pub unit: String,
  pub duration: Option<f64>,
  pub period: Option<String>,
}
pub(crate) struct Reading {
  pub kind: &'static str,
  pub meter: String,
  pub unit: String,
  pub label: Label,
  pub value: f64,
  pub resets_at: Option<String>,
}
#[derive(Serialize)]
pub(crate) struct QuotaSeries {
  pub provider: String,
  pub account: String,
  pub kind: String,
  pub meter: String,
  pub unit: String,
  pub label: Label,
  #[serde(skip_serializing_if = "Option::is_none")]
  pub resets_at: Option<String>,
  pub count: i64,
  pub points: Vec<(i64, f64)>,
}
impl ManagementStore {
  pub(crate) fn save_quota(
    &self,
    provider: &str,
    account: &str,
    at: i64,
    source: &str,
    readings: &[Reading],
  ) -> Result<(), RepositoryError> {
    let mut db = self.lock()?;
    let tx = db.transaction()?;
    for m in readings {
      let label = serde_json::to_string(&m.label).map_err(RepositoryError::internal)?;
      tx.prepare_cached("INSERT OR REPLACE INTO quota_samples(provider,account,kind,meter,unit,at_ms,value,label,resets_at,source) VALUES(?,?,?,?,?,?,?,?,?,?)")?
        .execute(params![provider,account,m.kind,m.meter,m.unit,at,m.value,label,m.resets_at,source])?;
    }
    tx.commit()?;
    Ok(())
  }

  pub(crate) fn quota_series(
    &self,
    from: i64,
    to: i64,
    latest_only: bool,
  ) -> Result<Vec<QuotaSeries>, RepositoryError> {
    let mut series = vec![];
    {
      let db = self.lock()?;
      // SQLite's single max() selects the accompanying label from the last observation.
      let mut statement = db.prepare(
        "SELECT provider,account,kind,meter,unit,label,max(at_ms),count(*),resets_at,value
        FROM quota_samples WHERE at_ms>=?1 AND at_ms<?2 GROUP BY provider,account,kind,meter,unit",
      )?;
      let mut samples = db.prepare(
        "SELECT at_ms,value FROM quota_samples WHERE provider=? AND account=?
        AND kind=? AND meter=? AND unit=? AND at_ms>=? AND at_ms<? ORDER BY at_ms",
      )?;
      let mut rows = statement.query(params![from, to])?;
      while let Some(row) = rows.next()? {
        let label =
          serde_json::from_str(&row.get::<_, String>(5)?).map_err(RepositoryError::internal)?;
        let last: i64 = row.get(6)?;
        let count: i64 = row.get(7)?;
        let mut item = QuotaSeries {
          provider: row.get(0)?,
          account: row.get(1)?,
          kind: row.get(2)?,
          meter: row.get(3)?,
          unit: row.get(4)?,
          label,
          resets_at: row.get(8)?,
          count,
          points: vec![],
        };
        if latest_only {
          item.points.push((last, row.get(9)?));
          series.push((std::cmp::Reverse(last), item));
          continue;
        }
        let mut points = samples.query(params![
          item.provider,
          item.account,
          item.kind,
          item.meter,
          item.unit,
          from,
          to
        ])?;
        while let Some(point) = points.next()? {
          item.points.push((point.get(0)?, point.get(1)?));
        }
        item.points = downsample(item.points);
        series.push((std::cmp::Reverse(last), item));
      }
    }
    series.sort_by_key(|s| s.0);
    Ok(series.into_iter().map(|s| s.1).collect())
  }
}
// Preserve first, minimum, maximum and last in each time bucket. Never average percentages
// across a reset. The full-resolution records stay in storage.
fn downsample(points: Vec<(i64, f64)>) -> Vec<(i64, f64)> {
  if points.len() <= 1000 {
    return points;
  }
  let start = points[0].0;
  let width = (points.last().unwrap().0 - start) / 250 + 1;
  let bucket = |t: i64| (t - start) / width;
  let mut out = Vec::with_capacity(1000);
  for chunk in points.chunk_by(|a, b| bucket(a.0) == bucket(b.0)) {
    let mut extremes = [chunk[0], chunk[0], chunk[0], chunk[chunk.len() - 1]];
    for &p in chunk {
      if p.1 < extremes[1].1 {
        extremes[1] = p;
      }
      if p.1 > extremes[2].1 {
        extremes[2] = p;
      }
    }
    extremes.sort_by_key(|p| p.0);
    for p in extremes {
      if out.last() != Some(&p) {
        out.push(p);
      }
    }
  }
  out
}
