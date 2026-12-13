//! Demand-driven subscriptions and transactional delivery. The same SQLite writer owns
//! the interest index and the facts that produce events. No independent event log.
pub(crate) mod render;
use super::{StorageError as Error, Transaction};
use crate::utils::time::unix_seconds as now;
use render::Presentation;
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
  collections::{HashMap, HashSet},
  sync::Arc,
};
use tokio::sync::Notify;
use uuid::Uuid;
type Result<T> = std::result::Result<T, Error>;
pub(super) const SCHEMA:&str="
CREATE TABLE IF NOT EXISTS auto_policy(owner TEXT PRIMARY KEY REFERENCES wish_objects(name) ON DELETE CASCADE,
 paused INTEGER NOT NULL DEFAULT 0, allow_wake INTEGER NOT NULL DEFAULT 0, hourly INTEGER NOT NULL DEFAULT 10, daily INTEGER NOT NULL DEFAULT 50, cooldown INTEGER NOT NULL DEFAULT 30, last INTEGER NOT NULL DEFAULT 0, hour INTEGER NOT NULL DEFAULT 0, day INTEGER NOT NULL DEFAULT 0, hcount INTEGER NOT NULL DEFAULT 0,dcount INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS auto_unlimited(owner TEXT PRIMARY KEY REFERENCES auto_policy(owner) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS auto_turn_policy(owner TEXT PRIMARY KEY REFERENCES auto_policy(owner) ON DELETE CASCADE,
 max_turns INTEGER NOT NULL CHECK(max_turns>0), unlimited_turns INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS auto_sub(id TEXT PRIMARY KEY,owner TEXT NOT NULL REFERENCES auto_policy(owner) ON DELETE CASCADE,
 source TEXT REFERENCES wish_objects(name) ON DELETE CASCADE, rule TEXT NOT NULL,enabled INTEGER NOT NULL,agent INTEGER NOT NULL, due INTEGER, secret TEXT, dropped INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS auto_render(sub TEXT PRIMARY KEY REFERENCES auto_sub(id) ON DELETE CASCADE, options TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS auto_projection(sub TEXT PRIMARY KEY REFERENCES auto_sub(id) ON DELETE CASCADE, fields TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS auto_agent_token(sub TEXT PRIMARY KEY REFERENCES auto_sub(id) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS auto_by_owner ON auto_sub(owner);
CREATE INDEX IF NOT EXISTS auto_by_source ON auto_sub(source);
CREATE INDEX IF NOT EXISTS auto_due ON auto_sub(due) WHERE enabled=1 AND due IS NOT NULL;
CREATE TABLE IF NOT EXISTS auto_event(id INTEGER PRIMARY KEY,body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS auto_delivery(id INTEGER PRIMARY KEY AUTOINCREMENT, sub TEXT NOT NULL REFERENCES auto_sub(id) ON DELETE CASCADE,event INTEGER NOT NULL REFERENCES auto_event(id),status TEXT NOT NULL, error TEXT,UNIQUE(sub,event));
CREATE TABLE IF NOT EXISTS auto_wait(delivery INTEGER PRIMARY KEY REFERENCES auto_delivery(id) ON DELETE CASCADE, due INTEGER NOT NULL, retries INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS auto_by_event ON auto_delivery(event);
CREATE INDEX IF NOT EXISTS auto_by_status ON auto_delivery(status,id);
CREATE TRIGGER IF NOT EXISTS auto_release AFTER DELETE ON auto_delivery BEGIN DELETE FROM auto_event WHERE id=OLD.event AND NOT EXISTS(SELECT 1 FROM auto_delivery WHERE event=OLD.event);END;
CREATE TABLE IF NOT EXISTS auto_receipt(sub TEXT NOT NULL REFERENCES auto_sub(id) ON DELETE CASCADE,token TEXT NOT NULL,at INTEGER NOT NULL,PRIMARY KEY(sub,token));";

pub(crate) const TYPES: &[&str] = &[
  "session.created",
  "message.user.created",
  "run.completed",
  "run.failed",
  "run.interrupted",
  "task.completed",
  "task.failed",
  "task.cancelled",
  "task.timeout",
  "timer.fired",
  "external.received",
  "custom.emitted",
];
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Rule {
  pub kind: String,
  pub mode: String,
  #[serde(default)]
  pub source: String,
  #[serde(default)]
  pub name: String,
  #[serde(default)]
  pub instruction: String,
  #[serde(default)]
  pub filter: String,
  #[serde(default)]
  pub once: bool,
  #[serde(default)]
  pub after: u64,
  #[serde(default)]
  pub interval: u64,
  #[serde(default)]
  pub equals: std::collections::BTreeMap<String, Value>,
}
pub(crate) struct Delivery {
  pub id: i64,
  pub sub: String,
  pub instruction: String,
  pub text: String,
  pub event: Value,
  pub keep: Option<u16>,
  pub agent: bool,
}
fn presentation(db: &Connection, id: &str) -> Result<Presentation> {
  let raw: Option<String> =
    db.query_row("SELECT options FROM auto_render WHERE sub=?", [id], |r| r.get(0)).optional()?;
  Ok(match raw {
    Some(s) => serde_json::from_str(&s)?,
    None => Presentation::default(),
  })
}
fn delay(db: &Connection, id: i64, sub: &str) -> Result<()> {
  let wait = presentation(db, sub)?.merge_ms;
  if wait > 0 {
    db.execute(
      "INSERT OR IGNORE INTO auto_wait(delivery,due) VALUES(?,?)",
      params![id, crate::utils::time::Timestamp::now().0 as i64 + i64::from(wait)],
    )?;
  }
  Ok(())
}
impl Rule {
  fn visible(&self, event: &Value, owner: &str, fields: &[String]) -> Value {
    if fields.is_empty() {
      // External IDs can be reply tickets. Cross-session sources identify which session to act on.
      let mut out = json!({"type":self.kind, "data":event["data"]});
      if self.kind == "external.received" {
        out["id"] = event["id"].clone();
      } else if self.kind != "timer.fired" && event["source"] != session_id(owner) {
        out["source"] = event["source"].clone();
      }
      return out;
    }
    let mut out = if self.name.trim().is_empty() {
      json!({"type":self.kind})
    } else {
      json!({"name":self.name})
    };
    for field in fields {
      if let Some(key) = field.strip_prefix("data.") {
        if let Some(value) = event["data"].get(key) {
          out["data"][key] = value.clone();
        }
      } else if let Some(value) = event.get(field) {
        out[field] = value.clone();
      }
    }
    out
  }
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub(crate) struct Policy {
  pub paused: bool,
  pub allow_wake: bool,
  pub unlimited: bool,
  pub max_turns: u32,
  pub unlimited_turns: bool,
  pub hourly: u32,
  pub daily: u32,
  pub cooldown: u32,
}
impl Default for Policy {
  fn default() -> Self {
    Self {
      paused: false,
      allow_wake: false,
      unlimited: false,
      max_turns: 8,
      unlimited_turns: false,
      hourly: 10,
      daily: 50,
      cooldown: 30,
    }
  }
}
#[derive(Default)]
pub(super) struct Index {
  routes: HashMap<String, HashMap<String, Vec<(String, Rule)>>>,
  context: HashSet<String>,
  watchers: HashSet<String>,
}
impl Index {
  pub(super) fn load(db: &Connection) -> Result<Self> {
    let mut index = Self::default();
    let mut q = db.prepare("SELECT id,owner,source,rule,enabled FROM auto_sub")?;
    let mut rows = q.query([])?;
    while let Some(row) = rows.next()? {
      let owner: String = row.get(1)?;
      let rule: Rule = serde_json::from_str(&row.get::<_, String>(3)?)?;
      index.watchers.insert(owner.clone());
      if rule.mode == "context" {
        index.context.insert(owner);
      }
      if row.get::<_, bool>(4)?
        && !matches!(rule.kind.as_str(), "external.received" | "timer.fired")
      {
        index
          .routes
          .entry(rule.kind.clone())
          .or_default()
          .entry(row.get::<_, Option<String>>(2)?.unwrap_or_default())
          .or_default()
          .push((row.get(0)?, rule));
      }
    }
    Ok(index)
  }
}
#[derive(Default, Clone)]
pub(super) struct State {
  pub index: Arc<Index>,
  pub signal: Arc<Notify>,
}
pub(crate) fn session_id(key: &str) -> String {
  key
    .strip_prefix("session/")
    .and_then(|v| hex::decode(v).ok())
    .and_then(|v| String::from_utf8(v).ok())
    .unwrap_or_default()
}
fn body(kind: &str, origin: &str, data: Value) -> Value {
  json!({"id":Uuid::new_v4().to_string(),"type":kind,"time":now(),"source":origin,"data":data})
}
fn read_rule(db: &Connection, id: &str) -> Result<Option<Rule>> {
  let raw: Option<String> = db
    .query_row("SELECT rule FROM auto_sub WHERE id=? AND enabled=1", [id], |r| r.get(0))
    .optional()?;
  Ok(raw.map(|s| serde_json::from_str(&s)).transpose()?)
}
fn put(
  db: &Connection,
  sub: &str,
  r: &Rule,
  event: &Value,
  shared: &mut Option<i64>,
) -> Result<bool> {
  if !r.equals.iter().all(|(k, v)| event["data"].get(k) == Some(v)) {
    return Ok(false);
  }
  // Bound pending work, including filters. Reject overflow without losing older work.
  let full:bool=db.query_row("SELECT (SELECT count(*) FROM auto_delivery WHERE sub=?1)>=128 OR (SELECT count(*) FROM auto_delivery)>=8192",[sub],|r|r.get(0))?;
  if full {
    db.execute("UPDATE auto_sub SET dropped=dropped+1 WHERE id=?", [sub])?;
    return Ok(false);
  }
  let event_id = if let Some(id) = *shared {
    id
  } else {
    db.execute("INSERT INTO auto_event(body) VALUES(?)", [event.to_string()])?;
    let id = db.last_insert_rowid();
    *shared = Some(id);
    id
  };
  let status = if r.filter.is_empty() && !r.once { &r.mode } else { "filter" };
  db.execute(
    "INSERT INTO auto_delivery(sub,event,status) VALUES(?,?,?)",
    params![sub, event_id, status],
  )?;
  if status == "wake" {
    delay(db, db.last_insert_rowid(), sub)?;
  }
  Ok(true)
}
impl Transaction<'_> {
  pub(crate) fn automation_signal(&self) -> Arc<Notify> {
    self.automation.signal.clone()
  }
  pub(crate) fn interested(&self, kind: &str) -> bool {
    self.automation.index.routes.contains_key(kind)
  }
  pub(crate) fn emit_fact(
    &mut self,
    kind: &str,
    key: &str,
    data: impl FnOnce() -> Value,
  ) -> Result<usize> {
    let Some(targets) = self.automation.index.routes.get(kind) else { return Ok(0) };
    if !targets.contains_key(key) && !targets.contains_key("") {
      return Ok(0);
    }
    let event = body(kind, &session_id(key), data());
    let mut shared = None;
    let mut accepted = 0;
    for (id, rule) in targets.get(key).into_iter().chain(targets.get("")).flatten() {
      if put(&self.sql, id, rule, &event, &mut shared)? {
        accepted += 1;
        self.signal_events = true;
      }
    }
    Ok(accepted)
  }
  pub(crate) fn user_event(&mut self, key: &str, entry: usize) -> Result<()> {
    self.emit_fact("message.user.created", key, || json!({"entry_id":entry}))?;
    Ok(())
  }
  pub(crate) fn background_event(&mut self, key: &str, event: &Value) -> Result<()> {
    if !["task.completed", "task.failed", "task.cancelled", "task.timeout"]
      .iter()
      .any(|k| self.interested(k))
    {
      return Ok(());
    }
    let result = &event["result"];
    let exit = result["exit_code"].as_i64().or(result["process"]["exit_code"].as_i64());
    let status = result["return_reason"]
      .as_str()
      .or(result["status"].as_str())
      .or(result["process"]["status"].as_str())
      .unwrap_or("");
    let kind = match status {
      _ if result["process"]["error"].as_str().is_some_and(|e| e.contains("hard timeout")) => {
        "task.timeout"
      }
      "interrupted" | "cancelled" | "killed" => "task.cancelled",
      "timeout" | "timed_out" => "task.timeout",
      "failed" | "unknown" => "task.failed",
      _ if result.get("error").is_some() || exit.is_some_and(|c| c != 0) => "task.failed",
      _ => "task.completed",
    };
    self.emit_fact(kind, key, || {
      json!({
        "task_id":event["id"],"tool":event["call"]["name"].as_str().unwrap_or("shell"),
        "exit_code":exit,"status":status
      })
    })?;
    Ok(())
  }
  fn changed(&mut self) {
    self.refresh_routes = true;
    self.signal_events = true;
  }
  pub(crate) fn revoke_agent_tokens(&self, key: &str) -> Result<()> {
    // A user may have rotated a token on an agent-created rule since delegation.
    // Revoke only credentials actually issued to the agent, never a user's replacement.
    self.sql.execute(
      "UPDATE auto_sub SET secret=NULL WHERE owner=? AND id IN (SELECT sub FROM auto_agent_token)",
      [key],
    )?;
    self.sql.execute(
      "DELETE FROM auto_agent_token WHERE sub IN (SELECT id FROM auto_sub WHERE owner=?)",
      [key],
    )?;
    Ok(())
  }
  pub(crate) fn rotate_token(&self, key: &str, id: &str, agent: bool) -> Result<Option<Value>> {
    let token = format!("{}{}", Uuid::new_v4().simple(), Uuid::new_v4().simple());
    let digest = crate::storage::blobs::blob_id(token.as_bytes());
    let changed = self.sql.execute(
      "UPDATE auto_sub SET secret=? WHERE owner=? AND id=? AND enabled=1 AND (NOT ? OR agent=1)
       AND json_extract(rule,'$.kind')='external.received'",
      params![digest, key, id, agent],
    )?;
    if changed == 0 {
      return Ok(None);
    }
    if agent {
      self.sql.execute("INSERT OR IGNORE INTO auto_agent_token(sub) VALUES(?)", [id])?;
    } else {
      self.sql.execute("DELETE FROM auto_agent_token WHERE sub=?", [id])?;
    }
    Ok(Some(json!({"id":id, "token":token})))
  }
  pub(crate) fn policy(&self, key: &str) -> Result<Policy> {
    Ok(
      self
        .sql
        .query_row(
          "SELECT paused,allow_wake,hourly,daily,cooldown,
                  EXISTS(SELECT 1 FROM auto_unlimited WHERE owner=?1), t.max_turns, t.unlimited_turns
           FROM auto_policy p LEFT JOIN auto_turn_policy t ON t.owner=p.owner WHERE p.owner=?1",
          [key],
          |r| {
            Ok(Policy {
              paused: r.get(0)?,
              allow_wake: r.get(1)?,
              hourly: r.get(2)?,
              daily: r.get(3)?,
              cooldown: r.get(4)?,
              unlimited: r.get(5)?,
              max_turns: r.get::<_, Option<u32>>(6)?.unwrap_or(Policy::default().max_turns),
              unlimited_turns: r.get::<_, Option<bool>>(7)?.unwrap_or(false),
            })
          },
        )
        .optional()?
        .unwrap_or_default(),
    )
  }
  pub(crate) fn set_policy(&mut self, key: &str, p: Policy) -> Result<()> {
    self.sql.execute("INSERT INTO auto_policy(owner,paused,allow_wake,hourly,daily,cooldown) VALUES(?,?,?,?,?,?) ON CONFLICT(owner) DO UPDATE SET paused=excluded.paused,allow_wake=excluded.allow_wake,hourly=excluded.hourly,daily=excluded.daily,cooldown=excluded.cooldown",params![key,p.paused,p.allow_wake,p.hourly,p.daily,p.cooldown])?;
    // An opt-in row leaves existing policies, numeric limits and usage counters intact.
    if p.unlimited {
      self.sql.execute("INSERT OR IGNORE INTO auto_unlimited(owner) VALUES(?)", [key])?;
    } else {
      self.sql.execute("DELETE FROM auto_unlimited WHERE owner=?", [key])?;
    }
    self.sql.execute(
      "INSERT INTO auto_turn_policy(owner,max_turns,unlimited_turns) VALUES(?,?,?)
       ON CONFLICT(owner) DO UPDATE SET max_turns=excluded.max_turns,unlimited_turns=excluded.unlimited_turns",
      params![key,p.max_turns,p.unlimited_turns],
    )?;
    if p.paused || !p.allow_wake {
      self.hold(key)?;
    }
    self.signal_events = true;
    Ok(())
  }
  fn hold(&self, key: &str) -> Result<()> {
    self.sql.execute("UPDATE auto_delivery SET status='inbox',error='paused' WHERE sub IN (SELECT id FROM auto_sub WHERE owner=?) AND status IN ('wake','starting')",[key])?;
    Ok(())
  }
  pub(crate) fn pause_events(&self, key: &str) -> Result<()> {
    if self.automation.index.watchers.contains(key) {
      self.sql.execute("UPDATE auto_policy SET paused=1 WHERE owner=?", [key])?;
      self.hold(key)?;
    }
    Ok(())
  }
  pub(crate) fn subscribe(
    &mut self,
    key: &str,
    source: Option<String>,
    rule: Rule,
    agent: bool,
    issue_token: bool,
    model_fields: &[String],
  ) -> Result<Option<Value>> {
    if self.sql.query_row("SELECT (SELECT count(*) FROM auto_sub)>=2048 OR (SELECT count(*) FROM auto_sub WHERE owner=?1)>=64 OR (?2 IS NOT NULL AND NOT EXISTS(SELECT 1 FROM wish_objects WHERE name=?2))",params![key,source],|r|r.get::<_,bool>(0))? {return Ok(None)}
    let id = Uuid::new_v4().to_string();
    let due = (rule.kind == "timer.fired").then(|| (now() + rule.after) as i64);
    self.sql.execute("INSERT OR IGNORE INTO auto_policy(owner) VALUES(?)", [key])?;
    self.sql.execute(
      "INSERT INTO auto_sub(id,owner,source,rule,enabled,agent,due) VALUES(?,?,?,?,1,?,?)",
      params![id, key, source, serde_json::to_string(&rule)?, agent, due],
    )?;
    if !model_fields.is_empty() {
      self.set_fields(&id, model_fields)?;
    }
    self.changed();
    if rule.kind == "external.received" && (!agent || issue_token) {
      return self.rotate_token(key, &id, agent);
    }
    Ok(Some(json!({"id":id,"token":null})))
  }
  fn set_fields(&self, id: &str, fields: &[String]) -> Result<()> {
    if fields.is_empty() {
      self.sql.execute("DELETE FROM auto_projection WHERE sub=?", [id])?;
    } else {
      self.sql.execute(
        "INSERT INTO auto_projection(sub,fields) VALUES(?,?) ON CONFLICT(sub) DO UPDATE SET fields=excluded.fields",
        params![id, serde_json::to_string(fields)?],
      )?;
    }
    Ok(())
  }
  pub(crate) fn edit_instruction(&mut self, id: &str, text: &str) -> Result<()> {
    self.sql.execute(
      "UPDATE auto_sub SET rule=json_set(rule,'$.instruction',?) WHERE id=?",
      params![text, id],
    )?;
    self.changed();
    Ok(())
  }
  pub(crate) fn set_presentation(&self, id: &str, options: &Presentation) -> Result<()> {
    self.sql.execute("INSERT INTO auto_render(sub,options) VALUES(?,?) ON CONFLICT(sub) DO UPDATE SET options=excluded.options",params![id,serde_json::to_string(options)?])?;
    Ok(())
  }
  pub(crate) fn render_rule(&self, key: &str, id: &str, agent: bool) -> Result<Option<Rule>> {
    let raw: Option<String> = self
      .sql
      .query_row(
        "SELECT rule FROM auto_sub WHERE owner=? AND id=? AND (NOT ? OR agent=1)",
        params![key, id, agent],
        |row| row.get(0),
      )
      .optional()?;
    Ok(raw.as_deref().map(serde_json::from_str).transpose()?)
  }
  pub(crate) fn project(
    &self,
    key: &str,
    id: &str,
    agent: bool,
    fields: &[String],
  ) -> Result<bool> {
    let allowed: bool = self.sql.query_row(
      "SELECT EXISTS(SELECT 1 FROM auto_sub WHERE id=? AND owner=? AND (NOT ? OR agent=1)
       AND json_extract(rule,'$.mode') IN ('context','wake'))",
      params![id, key, agent],
      |row| row.get(0),
    )?;
    if allowed {
      self.set_fields(id, fields)?;
    }
    Ok(allowed)
  }
  pub(crate) fn revoke_agent_rules(&mut self, key: &str) -> Result<()> {
    if self.sql.execute("DELETE FROM auto_sub WHERE owner=? AND agent=1", [key])? > 0 {
      self.changed();
    }
    Ok(())
  }
  pub(crate) fn unsubscribe(&mut self, key: &str, id: &str, agent: bool) -> Result<bool> {
    let n = self.sql.execute(
      "DELETE FROM auto_sub WHERE id=? AND owner=? AND (NOT ? OR agent=1)",
      params![id, key, agent],
    )?;
    if n > 0 {
      self.changed()
    }
    Ok(n > 0)
  }
  pub(crate) fn ack(&mut self, key: &str, id: i64, agent: bool) -> Result<bool> {
    Ok(self.sql.execute("DELETE FROM auto_delivery WHERE id=? AND status IN ('inbox','notified','error') AND sub IN (SELECT id FROM auto_sub WHERE owner=? AND (NOT ? OR agent=1))",params![id,key,agent])?>0)
  }
  pub(crate) fn overview(&self, key: &str, agent: bool, full: bool) -> Result<Value> {
    let mut subs = vec![];
    let mut inbox = vec![];
    let mut q = self.sql.prepare(
      "SELECT id,rule,enabled,agent,due,dropped,secret IS NOT NULL,f.fields
       FROM auto_sub s LEFT JOIN auto_projection f ON f.sub=s.id
       WHERE s.owner=? AND (NOT ? OR s.agent=1) ORDER BY s.rowid DESC",
    )?;
    let mut rows = q.query(params![key, agent])?;
    while let Some(row) = rows.next()? {
      let mut rule: Value = serde_json::from_str(&row.get::<_, String>(1)?)?;
      rule["id"] = json!(row.get::<_, String>(0)?);
      rule["enabled"] = json!(row.get::<_, bool>(2)?);
      rule["agent"] = json!(row.get::<_, bool>(3)?);
      rule["due"] = json!(row.get::<_, Option<i64>>(4)?);
      rule["dropped"] = json!(row.get::<_, i64>(5)?);
      if rule["kind"] == "external.received" {
        rule["has_token"] = json!(row.get::<_, bool>(6)?);
      }
      if !full {
        if let Some(o) = rule.as_object_mut() {
          o.retain(|key, _| {
            matches!(key.as_str(), "id" | "name" | "kind" | "enabled" | "mode" | "agent" | "due")
          });
        }
        subs.push(rule);
        continue;
      }
      if matches!(rule["mode"].as_str(), Some("wake" | "context")) {
        rule["presentation"] =
          json!(presentation(&self.sql, rule["id"].as_str().unwrap_or_default())?);
        rule["model_fields"] = match row.get::<_, Option<String>>(7)? {
          Some(raw) => serde_json::from_str(&raw)?,
          None => json!([]),
        };
      }
      subs.push(rule);
    }
    if !full {
      let count:i64=self.sql.query_row("SELECT count(*) FROM auto_delivery d JOIN auto_sub s ON s.id=d.sub WHERE s.owner=? AND s.agent=1 AND d.status NOT IN ('filter','starting')",[key],|r|r.get(0))?;
      return Ok(json!({"policy":self.policy(key)?,"subscriptions":subs,"inbox_count":count}));
    }
    let mut q=self.sql.prepare("SELECT d.id,d.sub,d.status,d.error,e.body FROM auto_sub s JOIN auto_delivery d ON d.sub=s.id JOIN auto_event e ON e.id=d.event WHERE s.owner=? AND d.status NOT IN ('filter','starting') AND (NOT ? OR s.agent=1) ORDER BY d.id LIMIT 100")?;
    let mut rows = q.query(params![key, agent])?;
    while let Some(row) = rows.next()? {
      let event: Value = serde_json::from_str(&row.get::<_, String>(4)?)?;
      inbox.push(json!({"id":row.get::<_,i64>(0)?,"subscription":row.get::<_,String>(1)?,"status":row.get::<_,String>(2)?,"error":row.get::<_,Option<String>>(3)?,"event":event}));
    }
    Ok(json!({"types":TYPES,"policy":self.policy(key)?,"subscriptions":subs,"inbox":inbox}))
  }
}

pub(crate) enum Work {
  Filter(i64, String, Value),
  Wake(i64, String),
  Notify(String),
  Wait(Option<u64>),
  More,
}
#[derive(PartialEq, Debug)]
pub(crate) enum Receipt {
  Unauthorized,
  Duplicate,
  Full,
  Accepted,
  Ignored,
}
impl Transaction<'_> {
  pub(crate) fn external(
    &mut self,
    sub: &str,
    token: &str,
    event_id: &str,
    data: Value,
  ) -> Result<Receipt> {
    let secret: Option<String> = self
      .sql
      .query_row("SELECT secret FROM auto_sub WHERE id=? AND secret IS NOT NULL", [sub], |r| {
        r.get(0)
      })
      .optional()?;
    if !secret.is_some_and(|s| {
      crate::utils::token::matches(&s, &crate::storage::blobs::blob_id(token.as_bytes()))
    }) {
      return Ok(Receipt::Unauthorized);
    }
    let hash = crate::storage::blobs::blob_id(event_id.as_bytes());
    let seen: bool = self.sql.query_row(
      "SELECT EXISTS(SELECT 1 FROM auto_receipt WHERE sub=? AND token=?)",
      params![sub, hash],
      |r| r.get(0),
    )?;
    if seen {
      return Ok(Receipt::Duplicate);
    }
    if self.sql.query_row(
      "SELECT count(*)>=60 FROM auto_receipt WHERE sub=? AND at>?",
      params![sub, now() as i64 - 60],
      |r| r.get::<_, bool>(0),
    )? {
      return Ok(Receipt::Full);
    }
    let Some(rule) = read_rule(&self.sql, sub)? else { return Ok(Receipt::Ignored) };
    if !rule.equals.iter().all(|(k, v)| data.get(k) == Some(v)) {
      return Ok(Receipt::Ignored);
    }
    let mut event = body("external.received", sub, data);
    event["id"] = json!(event_id);
    if !put(&self.sql, sub, &rule, &event, &mut None)? {
      return Ok(Receipt::Full);
    }
    // Bounded idempotency hashes, not a second copy of the events.
    self.sql.execute("INSERT INTO auto_receipt VALUES(?,?,?)", params![sub, hash, now() as i64])?;
    self.sql.execute("DELETE FROM auto_receipt WHERE sub=?1 AND rowid<=(SELECT rowid FROM auto_receipt WHERE sub=?1 ORDER BY rowid DESC LIMIT 1 OFFSET 256)",[sub])?;
    self.signal_events = true;
    Ok(Receipt::Accepted)
  }
  pub(crate) fn next_work(&mut self) -> Result<Work> {
    let time = now() as i64;
    let due: Option<(String, i64)> = self
      .sql
      .query_row(
        "SELECT id,due FROM auto_sub WHERE enabled=1 AND due IS NOT NULL ORDER BY due LIMIT 1",
        [],
        |r| Ok((r.get(0)?, r.get(1)?)),
      )
      .optional()?;
    if let Some((id, due)) = &due
      && *due <= time
    {
      if let Some(rule) = read_rule(&self.sql, id)? {
        let event = body("timer.fired", id, json!({"scheduled_at":due}));
        let accepted = put(&self.sql, id, &rule, &event, &mut None)?;
        let next = if rule.interval == 0 {
          (!accepted).then_some(time + 60)
        } else {
          let n = rule.interval as i64;
          Some(due + ((time - due) / n + 1) * n)
        };
        self.sql.execute("UPDATE auto_sub SET due=? WHERE id=?", params![next, id])?;
      }
      return Ok(Work::More);
    }
    let millis = crate::utils::time::Timestamp::now().0 as i64;
    // Never dispatch a second wake for a subscription while its head is being
    // claimed. A delayed/retrying head also owns its place in FIFO order.
    let row:Option<(i64,String,String,String)>=self.sql.query_row(
      "SELECT d.id,d.status,s.owner,s.rule FROM auto_delivery d JOIN auto_sub s ON s.id=d.sub
       LEFT JOIN auto_wait w ON w.delivery=d.id WHERE d.status IN ('filter','notify','wake')
       AND (w.due IS NULL OR w.due<=?1) AND (d.status!='wake' OR NOT EXISTS(
         SELECT 1 FROM auto_delivery p WHERE p.sub=d.sub AND p.id<d.id AND p.status IN ('starting','wake')))
       ORDER BY d.id LIMIT 1",[millis],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?))).optional()?;
    let Some((id, status, key, raw)) = row else {
      let waiting:Option<i64>=self.sql.query_row("SELECT min(w.due) FROM auto_wait w JOIN auto_delivery d ON d.id=w.delivery WHERE d.status='wake' AND w.due>?",[millis],|r|r.get(0))?;
      let next = waiting.into_iter().chain(due.map(|(_, d)| d * 1000)).min();
      return Ok(Work::Wait(next.map(|d| (d - millis).max(0) as u64)));
    };
    match status.as_str() {
      "filter" => {
        let rule: Rule = serde_json::from_str(&raw)?;
        let data: String = self.sql.query_row(
          "SELECT body FROM auto_event WHERE id=(SELECT event FROM auto_delivery WHERE id=?)",
          [id],
          |r| r.get(0),
        )?;
        Ok(Work::Filter(id, rule.filter, serde_json::from_str(&data)?))
      }
      "notify" => {
        self.sql.execute("UPDATE auto_delivery SET status='notified' WHERE id=?", [id])?;
        Ok(Work::Notify(session_id(&key)))
      }
      _ => {
        if let Some(reason) = self.wake_blocker(&key)? {
          self.defer_wake(id, &reason)?;
          return Ok(Work::More);
        }
        self.sql.execute("UPDATE auto_delivery SET status='starting' WHERE id=?", [id])?;
        Ok(Work::Wake(id, session_id(&key)))
      }
    }
  }
  pub(crate) fn filtered(
    &mut self,
    id: i64,
    pass: std::result::Result<bool, String>,
  ) -> Result<()> {
    let row:Option<(String,String)>=self.sql.query_row("SELECT s.id,s.rule FROM auto_delivery d JOIN auto_sub s ON s.id=d.sub WHERE d.id=? AND d.status='filter' AND s.enabled=1",[id],|r|Ok((r.get(0)?,r.get(1)?))).optional()?;
    let Some((sub, raw)) = row else { return Ok(()) };
    let rule: Rule = serde_json::from_str(&raw)?;
    match pass {
      Ok(false) => {
        self.sql.execute("DELETE FROM auto_delivery WHERE id=?", [id])?;
      }
      Err(e) => {
        self
          .sql
          .execute("UPDATE auto_delivery SET status='error',error=? WHERE id=?", params![e, id])?;
      }
      Ok(true) => {
        self.sql.execute("UPDATE auto_delivery SET status=? WHERE id=?", params![rule.mode, id])?;
        if rule.mode == "wake" {
          delay(&self.sql, id, &sub)?;
        }
        if rule.once {
          self.sql.execute("UPDATE auto_sub SET enabled=0,due=NULL WHERE id=?", [&sub])?;
          self.sql.execute("DELETE FROM auto_delivery WHERE sub=? AND status='filter'", [&sub])?;
          self.changed();
        }
      }
    }
    Ok(())
  }
  pub(crate) fn recover_activations(&self) -> Result<()> {
    self.sql.execute("UPDATE auto_delivery SET status='wake' WHERE status='starting'", [])?;
    Ok(())
  }
  pub(crate) fn retry_busy(&mut self, id: i64, reason: &str) -> Result<()> {
    let sub: Option<String> = self
      .sql
      .query_row("SELECT sub FROM auto_delivery WHERE id=? AND status='starting'", [id], |r| {
        r.get(0)
      })
      .optional()?;
    if let Some(sub) = sub
      && presentation(&self.sql, &sub)?.queue_busy
    {
      let due = crate::utils::time::Timestamp::now().0 as i64 + 1000;
      let changed=self.sql.execute("INSERT INTO auto_wait(delivery,due,retries) VALUES(?,?,1) ON CONFLICT(delivery) DO UPDATE SET due=excluded.due,retries=retries+1 WHERE retries<60",params![id,due])?;
      if changed > 0 {
        self.sql.execute("UPDATE auto_delivery SET status='wake' WHERE id=?", [id])?;
        self.signal_events = true;
        return Ok(());
      }
    }
    self.defer_wake(id, reason)
  }
  pub(crate) fn defer_wake(&mut self, id: i64, reason: &str) -> Result<()> {
    self.signal_events = true;
    self.sql.execute("UPDATE auto_delivery SET status='inbox',error=? WHERE id=? AND status IN ('wake','starting')",params![reason,id])?;
    Ok(())
  }
  // Check both at dispatch and when claiming the event. A policy may change in between.
  fn wake_blocker(&self, key: &str) -> Result<Option<String>> {
    let reason = self
      .sql
      .query_row(
        "SELECT CASE
         WHEN paused THEN 'paused'
         WHEN NOT allow_wake THEN 'wake disabled'
         WHEN EXISTS(SELECT 1 FROM auto_unlimited WHERE owner=?1) THEN NULL
         WHEN day=?2/86400 AND dcount>=daily THEN 'daily activation budget reached'
         WHEN hour=?2/3600 AND hcount>=hourly THEN 'hourly activation budget reached'
         WHEN last+cooldown>?2 THEN 'activation cooldown'
       END FROM auto_policy WHERE owner=?1",
        params![key, now() as i64],
        |r| r.get(0),
      )
      .optional()?;
    Ok(reason.unwrap_or_else(|| Some("wake disabled".into())))
  }
  pub(crate) fn take_events(&mut self, key: &str, wake: Option<i64>) -> Result<Vec<Delivery>> {
    if wake.is_none() && !self.automation.index.context.contains(key) {
      return Ok(vec![]);
    }
    if let Some(id) = wake {
      if self.wake_blocker(key)?.is_some() || !self.sql.query_row("SELECT EXISTS(SELECT 1 FROM auto_delivery d JOIN auto_sub s ON s.id=d.sub WHERE s.owner=? AND d.id=? AND d.status='starting')",params![key,id],|r|r.get::<_,bool>(0))? {return Ok(vec![])}
      let t = now() as i64;
      self.sql.execute("UPDATE auto_policy SET last=?2, hcount=CASE WHEN hour=?2/3600 THEN hcount+1 ELSE 1 END,hour=?2/3600,dcount=CASE WHEN day=?2/86400 THEN dcount+1 ELSE 1 END,day=?2/86400 WHERE owner=?1",params![key,t])?;
    }
    let mut out = vec![];
    let mut q = self.sql.prepare(
      "SELECT d.id,s.rule,e.body,f.fields,s.id,s.agent FROM auto_sub s
       LEFT JOIN auto_projection f ON f.sub=s.id
       JOIN auto_policy p ON p.owner=s.owner JOIN auto_delivery d ON d.sub=s.id
       JOIN auto_event e ON e.id=d.event
       WHERE s.owner=?1 AND NOT p.paused AND
       ((?2 IS NOT NULL AND ((d.status='starting' AND d.id=?2) OR
          (d.status='wake' AND d.id>?2 AND d.sub=(SELECT sub FROM auto_delivery WHERE id=?2)))) OR
          (?2 IS NULL AND d.status='context'))
       ORDER BY d.id LIMIT 8",
    )?;
    let mut rows = q.query(params![key, wake])?;
    let mut total = 0;
    let mut ids = vec![];
    let mut group = None;
    while let Some(row) = rows.next()? {
      let id: i64 = row.get(0)?;
      let rule: Rule = serde_json::from_str(&row.get::<_, String>(1)?)?;
      let raw: String = row.get(2)?;
      total += raw.len() + rule.instruction.len();
      if total > 32768 && !out.is_empty() {
        break;
      }
      let event = serde_json::from_str(&raw)?;
      let fields: Vec<String> = row
        .get::<_, Option<String>>(3)?
        .as_deref()
        .map(serde_json::from_str)
        .transpose()?
        .unwrap_or_default();
      let sub: String = row.get(4)?;
      let options = presentation(&self.sql, &sub)?;
      if wake.is_some() {
        if ids.is_empty() {
          group = options.group(&event);
        } else if options.merge_ms == 0 || group.is_none() || group != options.group(&event) {
          break;
        }
      }
      let (text, instruction) = options.render(&rule, key, &fields, &event);
      out.push(Delivery {
        id,
        sub,
        instruction,
        event,
        text,
        keep: options.keep,
        agent: row.get(5)?,
      });
      ids.push(id);
      if wake.is_some() && options.merge_ms == 0 {
        break;
      }
    }
    drop(rows);
    drop(q);
    if wake.is_some() {
      self.signal_events = true;
    }
    for id in ids {
      self.sql.execute("DELETE FROM auto_delivery WHERE id=?", [id])?;
    }
    Ok(out)
  }
}
