//! Releasing what sessions keep but no longer use: the history their context has moved past, and
//! the attachments, images and command output only that history named.
use crate::storage::management::SessionScope;
use crate::{
  application::{
    app::App,
    error::{ApplicationError, blocking},
  },
  session::SessionError,
  utils::time::Timestamp,
};
use crate::{
  session::resources::is_execution_id,
  storage::{
    data_dir::DataDir,
    files::{ResourceFiles, release_resources, size, with_suffix},
    resources::is_resource_id,
  },
};
use futures_util::{StreamExt, stream};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{collections::HashSet, sync::Arc};

#[derive(Clone, Copy, PartialEq, Eq, serde::Serialize, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
enum Scope {
  #[default]
  All,
  History,
  Attachments,
  Shell,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PruneRequest {
  /// The sessions to prune; every session when absent.
  #[serde(default)]
  sessions: Option<Vec<String>>,
  /// Unix milliseconds: only what was recorded earlier goes. Without it, everything unused goes.
  #[serde(default)]
  before: Option<u64>,
  /// Tell what would go and change nothing.
  #[serde(default)]
  dry_run: bool,
  #[serde(default)]
  archive: bool,
  /// Use history only to select hidden attachments. Keep the records and command output.
  #[serde(default)]
  attachments_only: bool,
  #[serde(default)]
  scope: Scope,
}

#[derive(Default)]
struct CleanupSummary {
  messages: u64,
  events: u64,
  files: u64,
  stale_entries: u64,
  unreadable_jobs: u64,
  history_bytes: u64,
  file_bytes: u64,
}
impl CleanupSummary {
  fn add(&mut self, other: &CleanupSummary) {
    self.messages += other.messages;
    self.events += other.events;
    self.files += other.files;
    self.stale_entries += other.stale_entries;
    self.unreadable_jobs += other.unreadable_jobs;
    self.history_bytes += other.history_bytes;
    self.file_bytes += other.file_bytes;
  }
  fn describe(&self) -> Value {
    json!({
      "messages": self.messages,
      "events": self.events,
      "files": self.files,
      "stale_entries": self.stale_entries,
      "unreadable_jobs": self.unreadable_jobs,
      "bytes": {"history": self.history_bytes, "files": self.file_bytes, "total": self.history_bytes + self.file_bytes},
    })
  }
}

/// Prunes each session in turn and shrinks the database once at the end. A running session is
/// skipped and reported rather than waited for.
pub async fn prune(app: Arc<App>, input: PruneRequest) -> Result<Value, ApplicationError> {
  app.lifecycle.require_open()?;
  if input.attachments_only && input.scope != Scope::All {
    return Err(ApplicationError::invalid("conflicting cleanup scopes"));
  }
  let scope = if input.attachments_only { Scope::Attachments } else { input.scope };
  if scope != Scope::All && input.archive {
    return Err(ApplicationError::invalid("archive requires full cleanup"));
  }
  let files_only = matches!(scope, Scope::Attachments | Scope::Shell);
  let every = input.sessions.is_none();
  let ids = match input.sessions {
    Some(ids) => ids,
    None => {
      let management = app.management.clone();
      blocking(move || {
        Ok(
          management
            .list_all(SessionScope::All, None)?
            .iter()
            .filter_map(|record| record["session"]["id"].as_str().map(str::to_owned))
            .collect(),
        )
      })
      .await?
    }
  };
  let (apply, before) = (!input.dry_run, input.before.map(Timestamp));
  let database = app.data_dir.database();
  let database_bytes = move || -> u64 {
    ["", "-wal"].iter().map(|suffix| size(&with_suffix(&database, suffix)).unwrap_or(0)).sum()
  };
  let initial = database_bytes();
  let (mut total, mut sessions, mut skipped) = (CleanupSummary::default(), Vec::new(), Vec::new());
  let batch = (apply && input.archive).then(|| uuid::Uuid::new_v4().to_string());
  let mut archives = vec![];
  let permit = if batch.is_some() { Some(Arc::new(super::archives::permit()?)) } else { None };
  // Limit readers across simultaneous previews. Mutations must run serially in
  // request order; the per-session guards remain identical on both paths.
  static READERS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(6);
  enum Outcome {
    Missing,
    Skipped(Value),
    Measured(String, CleanupSummary, Option<Value>),
  }
  let jobs = stream::iter(ids.into_iter().enumerate())
    .map(|(index, id)| {
      let app = app.clone();
      let batch_id = batch.clone();
      let permit = permit.clone();
      let work = async move {
        let reader = if apply {
          None
        } else {
          Some(READERS.acquire().await.map_err(ApplicationError::internal)?)
        };
        let opening = app.lock_session_open(&id).await;
        let slot = app.cached_session(&id).await;
        let db = app.management.clone();
        let owner = id.clone();
        let record = match blocking(move || Ok(db.read(&owner)?)).await {
          Ok(record) => record,
          Err(e) if every && e.kind == super::error::ErrorKind::NotFound => {
            return Ok(Outcome::Missing);
          }
          Err(e) => return Err(e),
        };
        let (mut hot, publication) = if let Some(slot) = &slot {
          let Some(session) = slot.lock_idle().await else {
            return Ok(Outcome::Skipped(json!({"id":id,"reason":"running"})));
          };
          let Ok(publication) = slot.resource_publication.clone().try_write_owned() else {
            return Ok(Outcome::Skipped(json!({"id":id,"reason":"uploading"})));
          };
          (Some(session), Some(publication))
        } else {
          (None, None)
        };
        let data_dir = app.data_dir.clone();
        let target = id.clone();
        let worker = app.clone();

        let result = super::error::package_work(batch_id.is_some(), move || {
          let _reader = reader;
          let _permit = permit;
          let _opening = opening;
          let _publication = publication;
          if let Some(slot) = &slot {
            slot.require_live()?;
          }
          if slot.as_ref().is_some_and(|s| s.tools.background.is_active()) {
            return Ok(None);
          }
          if let Some(shell) = slot.as_ref().and_then(|s| s.tools.tasks()) {
            let tasks = shell.list().map_err(ApplicationError::internal)?;
            if tasks["tasks"]
              .as_array()
              .into_iter()
              .flatten()
              .any(|task| task["process"]["status"] == "running")
            {
              return Ok(None);
            }
          }
          let mut cold;
          let (session, aliases) =
            if let (Some(session), Some(slot)) = (hot.as_deref_mut(), slot.as_ref()) {
              (session, slot.aliases.snapshot())
            } else {
              cold = crate::session::Session::load(worker.storage.clone(), &target)?;
              if !cold.get_state().is_stable() {
                return Ok(None);
              }
              (
                &mut cold,
                super::env_aliases::Aliases::snapshot_existing(&data_dir.resources(&target))?,
              )
            };
          let sender = session.create_sender();
          let _frozen = sender.freeze_publication()?;
          let references = super::library_cleanup::references(aliases);
          let measured = if !apply {
            session.measure_history_while_frozen(
              before,
              if scope == Scope::History { None } else { Some(Arc::new(references.clone())) },
            )
          } else {
            session.prune_history_while_frozen(
              before,
              scope == Scope::All && batch_id.is_none(),
              Arc::new(references.clone()),
              None,
            )
          };
          let mut history = match measured {
            Ok(history) => history,
            Err(SessionError::Busy) => return Ok(None),
            Err(error) => return Err(error.into()),
          };
          if scope == Scope::History {
            // Remember only names, not messages, so a later file sweep can still
            // find resources whose last history reference is being removed.
            if apply {
              // Write first: a failure must never orphan the bytes. On a failed
              // prune the retained history still protects all recorded names.
              let existing = history
                .resources
                .iter()
                .filter(|name| {
                  (is_execution_id(name) && data_dir.shell(&target).join(name).is_dir())
                    || (is_resource_id(name) && data_dir.resources(&target).join(name).is_file())
                })
                .cloned()
                .collect();
              worker.management.defer_cleanup(
                &target,
                &existing,
                before.unwrap_or_else(Timestamp::now).0,
              )?;
              session.prune_history_while_frozen(
                before,
                true,
                Arc::new(references),
                Some(history.selection),
              )?;
              if (history.messages > 0 || history.events > 0)
                && let Some(slot) = &slot
              {
                let _ = slot.events.send(json!({"type":"history_pruned"}));
              }
            }
            return Ok(Some((
              CleanupSummary {
                messages: history.messages,
                events: history.events,
                history_bytes: history.bytes,
                ..Default::default()
              },
              None,
            )));
          }
          let protected = session.resource_dependencies(references.clone())?;
          let deferred = worker.management.deferred_cleanup(&target, before.map(|t| t.0))?;
          if !deferred.is_empty() {
            // A later message, event or pending input can reuse a deferred name.
            // Never treat a past selection as current permission to delete it.
            let mut used = HashSet::new();
            for page in session.reader().get_entries().pages(0) {
              for entry in page?.items {
                references(&entry.message, &mut used);
              }
            }
            for page in session.reader().get_events().pages(0) {
              for event in page?.items {
                crate::session::resources::collect(&json!(event), &mut used);
              }
            }
            history.resources.extend(deferred.difference(&used).cloned());
          }
          history.resources.retain(|name| !protected.contains(name));
          let mut plan = plan_files(
            &data_dir,
            &target,
            &history.resources,
            &protected,
            scope,
            slot.as_ref().and_then(|s| s.tools.tasks()),
          )
          .map_err(ApplicationError::internal)?;
          let dir = data_dir.resources(&target);
          let mut archive = None;
          let package_lock;
          let _package_guard;
          if let Some(batch) = batch_id {
            let hidden = crate::storage::resources::library::release_hidden(
              &worker.management,
              &target,
              &dir,
              &plan.candidates,
              false,
            )?;
            plan.candidates = hidden.ids.iter().cloned().collect();
            if history.messages + history.events + hidden.ids.len() as u64 > 0
              || release_resources(&plan.resources, false)
                .map_err(ApplicationError::internal)?
                .resources
                > 0
            {
              let mut w = super::archives::Writer::new(
                &worker,
                "history_prune",
                Some(&target),
                record["session"]["name"].as_str().unwrap_or(&target),
                Some(&batch),
                false,
              )?;
              super::archives::session::records(
                &worker,
                &target,
                &mut w,
                Some(&history.selection),
                true,
              )?;
              if !hidden.ids.is_empty() {
                super::archives::library_files(&worker, &target, &mut w, &dir, &hidden.ids)?;
              }
              let shell = data_dir.shell(&target);
              for resource in &plan.resources {
                let path = match resource {
                  ResourceFiles::Directory { path } | ResourceFiles::File { path, .. } => path,
                };
                if let Ok(relative) = path.strip_prefix(&dir) {
                  w.tree(&dir, relative, "resources")?;
                } else {
                  w.tree(
                    &shell,
                    path.strip_prefix(&shell).map_err(ApplicationError::internal)?,
                    "shell",
                  )?;
                }
              }
              let manifest = w.finish()?;
              package_lock = super::archives::package_lock(super::archives::package_id(&manifest)?);
              _package_guard = package_lock.lock().map_err(ApplicationError::internal)?;
              super::archives::persist(&worker, &manifest, None)?;
              if let Err(e) = session.prune_history_while_frozen(
                before,
                true,
                Arc::new(references.clone()),
                Some(history.selection),
              ) {
                super::archives::discard_unapplied(&worker, &manifest)?;
                return Err(e.into());
              }
              archive = Some(manifest);
            }
          }
          let tool_slot = slot.clone();
          let released = {
            let released =
              release_resources(&plan.resources, apply).map_err(ApplicationError::internal)?;
            let resources = if plan.candidates.is_empty() {
              Default::default()
            } else {
              crate::storage::resources::library::release_hidden(
                &worker.management,
                &target,
                &dir,
                &plan.candidates,
                apply,
              )?
            };
            if apply && !deferred.is_empty() {
              worker.management.finish_cleanup(
                &target,
                resources.ids.iter().map(String::as_str).chain(
                  history
                    .resources
                    .intersection(&deferred)
                    .filter(|id| is_execution_id(id) && scope != Scope::Attachments)
                    .map(String::as_str),
                ),
              )?;
            }
            if apply
              && scope == Scope::All
              && let Some(shell) = tool_slot.as_ref().and_then(|s| s.tools.tasks())
            {
              shell.forget_removed();
            }
            CleanupSummary {
              files: released.resources + resources.unused_hidden,
              stale_entries: resources.stale_entries,
              unreadable_jobs: plan.unreadable_jobs,
              file_bytes: released.bytes + resources.bytes,
              ..Default::default()
            }
          };
          if apply
            && (released.files > 0
              || released.stale_entries > 0
              || (!files_only && (history.messages > 0 || history.events > 0)))
            && let Some(slot) = &slot
          {
            let _ = slot.events.send(json!({"type": "history_pruned"}));
          }
          if files_only {
            return Ok(Some((released, None)));
          }
          Ok(Some((
            CleanupSummary {
              messages: history.messages,
              events: history.events,
              history_bytes: history.bytes,
              ..released
            },
            archive,
          )))
        })
        .await?;
        Ok(match result {
          Some((released, archive)) => Outcome::Measured(id, released, archive),
          None => Outcome::Skipped(json!({"id":id,"reason":"running"})),
        })
      };
      async move { (index, work.await) }
    })
    .buffer_unordered(if apply { 1 } else { 6 });
  futures_util::pin_mut!(jobs);
  while let Some((index, result)) = jobs.next().await {
    let (id, released, archive) = match result? {
      Outcome::Measured(id, released, archive) => (id, released, archive),
      Outcome::Missing => continue,
      Outcome::Skipped(item) => {
        skipped.push((index, item));
        continue;
      }
    };
    if let Some(m) = archive {
      archives.push(m);
    }
    total.add(&released);
    let mut item = released.describe();
    item["id"] = json!(id);
    sessions.push((index, item));
  }
  // Long histories must not stall dispatch of other readers. Restore request order here.
  let ordered = |mut rows: Vec<(usize, Value)>| {
    rows.sort_unstable_by_key(|(i, _)| *i);
    rows.into_iter().map(|(_, row)| row).collect::<Vec<_>>()
  };
  let sessions = ordered(sessions);
  let skipped = ordered(skipped);
  let mut result = total.describe();
  result["scope"] = json!(scope);
  result["supports_attachments_only"] = json!(true);
  result["sessions"] = json!(sessions);
  result["skipped"] = json!(skipped);
  if let Some(batch) = &batch {
    result["batch_id"] = json!(batch);
    result["archives"] = json!(archives);
  }
  if apply && !files_only {
    if batch.is_some() {
      app.reclaim.notify_one();
    } else if total.history_bytes > 0 {
      let storage = app.storage.clone();
      blocking(move || storage.vacuum().map_err(ApplicationError::from)).await?;
    }
    result["database"] = json!({"before": initial, "after": database_bytes()});
  }
  Ok(result)
}

/// Select resource paths while the session lock is held. Running shell output is retained.
struct FilePlan {
  resources: Vec<ResourceFiles>,
  candidates: HashSet<String>,
  unreadable_jobs: u64,
}
fn plan_files(
  data_dir: &DataDir,
  id: &str,
  names: &HashSet<String>,
  protected: &HashSet<String>,
  scope: Scope,
  shell: Option<&crate::task::TaskManager>,
) -> std::io::Result<FilePlan> {
  let resources = data_dir.resources(id);
  let executions = data_dir.shell(id);
  if scope == Scope::Shell {
    let mut resources = Vec::new();
    if executions.symlink_metadata().is_ok_and(|m| m.is_dir()) {
      for name in names {
        if !is_execution_id(name) || shell.is_some_and(|s| s.is_running(name)) {
          continue;
        }
        let dir = executions.join(name);
        let path = dir.join("output.log");
        if dir.symlink_metadata().is_ok_and(|m| m.is_dir())
          && path.symlink_metadata().is_ok_and(|m| m.is_file() && m.len() > 0)
        {
          resources.push(ResourceFiles::File { path, companions: vec![] });
        }
      }
    }
    return Ok(FilePlan { resources, candidates: HashSet::new(), unreadable_jobs: 0 });
  }
  let attachments_only = scope == Scope::Attachments;
  let mut job_resources = Vec::new();
  let mut retained_artifacts = protected.clone();
  let unreadable_jobs = super::legacy_media_jobs::visit(&resources, |path, job| {
    if !attachments_only && job.terminal() && job.id.as_ref().is_some_and(|id| names.contains(id)) {
      job_resources.push(ResourceFiles::File { path, companions: vec![] });
    } else {
      retained_artifacts.extend(job.resource_ids());
    }
  })?;
  // Keep recoverable job records alongside their artifacts when ownership could
  // not be established. Independent task/MCP history can still be reclaimed.
  if unreadable_jobs > 0 {
    job_resources.clear();
  }
  // Re-check visibility while holding the same lock as show/pin and remove the
  // metadata with the bytes. A concurrent add-to-Library operation cannot be lost.
  let candidates = names
    .iter()
    .filter(|name| {
      unreadable_jobs == 0 && is_resource_id(name) && !retained_artifacts.contains(*name)
    })
    .cloned()
    .collect();
  if attachments_only {
    return Ok(FilePlan { resources: vec![], candidates, unreadable_jobs });
  }
  // MCP results use hash.ext rather than the regular resource directory.
  if let Ok(entries) = std::fs::read_dir(data_dir.mcp_files(id)) {
    for entry in entries.flatten() {
      let path = entry.path();
      if path.file_stem().and_then(|s| s.to_str()).is_some_and(|id| names.contains(id)) {
        job_resources.push(ResourceFiles::File { path, companions: vec![] });
      }
    }
  }
  let mut resources: Vec<_> = names
    .iter()
    .filter_map(|name| {
      if let Some(snapshot) =
        name.strip_prefix("snapshot:").filter(|id| uuid::Uuid::parse_str(id).is_ok())
      {
        Some(ResourceFiles::File {
          path: executions.join("web-fetch").join(format!("{snapshot}.json")),
          companions: vec![],
        })
      } else if is_execution_id(name) && !shell.is_some_and(|shell| shell.is_running(name)) {
        Some(ResourceFiles::Directory { path: executions.join(name) })
      } else {
        None
      }
    })
    .collect();
  resources.extend(job_resources);

  Ok(FilePlan { resources, candidates, unreadable_jobs })
}
