//! Host-side file broker. Names within pinned roots are opened by the kernel in
//! a single constrained lookup. Only the broker sees file descriptors.
use super::{SessionSlot, permissions::*};
use crate::application::capabilities::ToolSwitches;
use rustix::fs::{self as sys, Mode, OFlags as O, ResolveFlags as R};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
  collections::{BTreeMap, BTreeSet},
  fs::File,
  io::{self, Read, Write},
  os::unix::fs::MetadataExt,
  path::{Path, PathBuf},
  sync::Arc,
};
const MAX: usize = 4 << 20;
const BUDGET: usize = 16 << 20;
const DENIED: &str = "permission denied";
type Result<T> = std::result::Result<T, String>;
fn err(e: impl std::fmt::Display) -> String {
  e.to_string()
}
struct Root {
  path: PathBuf,
  mask: u8,
  dir: Option<File>,
}
#[derive(Clone)]
struct Change {
  before: Option<Vec<u8>>,
  after: Option<Vec<u8>>,
  mode: Mode,
}
pub(super) struct Files {
  slot: Arc<SessionSlot>,
  roots: BTreeMap<PathBuf, Root>,
  edits: BTreeMap<PathBuf, Change>,
  dirs: BTreeSet<PathBuf>,
  reads: BTreeMap<PathBuf, [u8; 32]>,
}
fn open(root: &Root, rel: &Path, extra: O) -> io::Result<File> {
  let dir = root.dir.as_ref().ok_or(io::ErrorKind::NotFound)?;
  let rel = if rel.as_os_str().is_empty() { Path::new(".") } else { rel };
  Ok(
    sys::openat2(
      dir,
      rel,
      O::CLOEXEC
        | O::NOFOLLOW
        | extra
        | if extra.contains(O::PATH) { O::empty() } else { O::RDONLY | O::NONBLOCK },
      Mode::empty(),
      R::BENEATH | R::NO_SYMLINKS | R::NO_MAGICLINKS | R::NO_XDEV,
    )?
    .into(),
  )
}
fn directory(path: &Path) -> io::Result<File> {
  Ok(
    sys::openat2(
      sys::CWD,
      path,
      O::RDONLY | O::CLOEXEC | O::DIRECTORY,
      Mode::empty(),
      R::NO_SYMLINKS | R::NO_MAGICLINKS,
    )?
    .into(),
  )
}
fn invalid() -> String {
  "invalid script arguments".into()
}
impl Files {
  pub(super) async fn new(slot: Arc<SessionSlot>, settings: &ToolSwitches) -> Result<Self> {
    let app = slot.app.upgrade().ok_or("closed")?;
    let config = app.config_file.lock().await.path.clone();
    let update = slot.update_lock.clone().lock_owned().await;
    let settings = settings.clone();
    tokio::task::spawn_blocking(move || {
      let _update = update;
      slot.require_live().map_err(err)?;
      let d = slot.get_descriptor();
      if d.tools != settings || settings.shell {
        return Err(DENIED.into());
      }
      let data = &app.data_dir;
      let p = settings.script_permissions;
      let mut roots = BTreeMap::new();
      let mut mount = |name: &str, path: PathBuf, mask: u8| {
        if mask != 0 {
          let dir = directory(&path).ok();
          roots.insert(PathBuf::from(name), Root { path, mask, dir });
        }
      };
      if p.workspace != 0 {
        let path =
          crate::application::workspace::ensure(data, &d.id, d.has_workspace).map_err(err)?;
        if !d.has_workspace {
          slot
            .edit_descriptor(None, |d| {
              d.has_workspace = true;
              Ok(())
            })
            .map_err(err)?;
          slot.aliases.set_workspace(&path);
        }
        mount("/workspace", path, p.workspace);
      }
      mount("/blobs", slot.blob_dir.clone(), p.blobs);
      // Pin the result mount before the first MCP call, even for a session that
      // has never run a shell command. No new read permission is implied.
      if p.mcp && p.shell != 0 {
        crate::application::workspace::directory(&data.shell_root(), true).map_err(err)?;
        crate::application::workspace::directory(&data.shell(&d.id), true).map_err(err)?;
      }
      mount("/shell", data.shell(&d.id), p.shell);
      let data = std::fs::canonicalize(data.root()).map_err(err)?;
      let config = std::fs::canonicalize(config).map_err(err)?;
      let memory = data.join("memory");
      if !protected(&memory, &config) {
        mount("/memory", memory, p.memory);
      }
      for (i, m) in p.directories.into_iter().enumerate() {
        if reserved(&m.path, &data, &config) {
          continue;
        }
        mount(&format!("/allowed/{}", i + 1), m.path, m.permissions);
      }
      Ok(Self {
        slot,
        roots,
        edits: BTreeMap::new(),
        dirs: BTreeSet::new(),
        reads: BTreeMap::new(),
      })
    })
    .await
    .map_err(err)?
  }
  fn path(&self, text: &str) -> Result<PathBuf> {
    if text.len() > 4096 || text.contains('\0') || text.is_empty() {
      return Err(DENIED.into());
    }
    // Resolve the alias to its virtual root before expanding host paths. Both
    // spellings must share the permission check, staged edits and conflict keys.
    let raw = Path::new(text);
    let memory_path;
    let text = if let Ok(relative) =
      raw.strip_prefix("$WISH_MEMORY").or_else(|_| raw.strip_prefix("${WISH_MEMORY}"))
    {
      memory_path = Path::new("/memory").join(relative);
      memory_path.to_str().ok_or_else(invalid)?
    } else {
      text
    };
    let expanded = if text.contains("$WISH_") || text.contains("${WISH_") {
      self.slot.aliases.expand(text).map_err(err)?
    } else {
      text.into()
    };
    let path = Path::new(&expanded);
    if path.components().any(|v| matches!(v, std::path::Component::ParentDir))
      || path.components().count() > 64
    {
      return Err(DENIED.into());
    }
    let mut path = Path::new("/workspace").join(path);
    if !path.starts_with("/memory") && !self.roots.keys().any(|k| path.starts_with(k)) {
      for (name, root) in &self.roots {
        if let Ok(rel) = path.strip_prefix(&root.path) {
          path = name.join(rel);
          break;
        }
      }
    }
    let path = path.components().collect::<PathBuf>();
    self.root(&path, 0)?;
    Ok(path)
  }
  fn root<'a>(&self, path: &'a Path, need: u8) -> Result<(&Root, &'a Path)> {
    for (name, root) in &self.roots {
      if let Ok(rel) = path.strip_prefix(name) {
        if root.mask & need != need
          || (name == Path::new("/blobs")
            && !rel.as_os_str().is_empty()
            && !crate::storage::blobs::is_blob_id(rel.to_str().unwrap_or("")))
        {
          break;
        }
        return Ok((root, rel));
      }
    }
    Err(format!("{DENIED}: {}", path.display()))
  }
  fn disk(&self, path: &Path, limit: usize) -> Result<Option<(Vec<u8>, Mode)>> {
    let (root, rel) = self.root(path, 0)?;
    // Reject devices, pipes and multiply linked files before opening for data.
    let handle = match open(root, rel, O::PATH) {
      Ok(f) => f,
      Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
      Err(e) => return Err(err(e)),
    };
    let kind = handle.metadata().map_err(err)?;
    if !kind.is_file() || kind.nlink() != 1 {
      return Err("not a private regular file".into());
    }
    let f = match open(root, rel, O::empty()) {
      Ok(f) => f,
      Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
      Err(e) => return Err(err(e)),
    };
    let m = f.metadata().map_err(err)?;
    if !m.is_file() || m.nlink() != 1 || m.ino() != kind.ino() || m.dev() != kind.dev() {
      return Err("not a private regular file".into());
    }
    if m.len() > limit as u64 {
      return Err("file too large".into());
    }
    let mut b = vec![];
    f.take(limit as u64 + 1).read_to_end(&mut b).map_err(err)?;
    if b.len() > limit {
      return Err("file too large".into());
    }
    Ok(Some((b, Mode::from_bits_truncate(m.mode() & 0o777))))
  }
  pub(super) fn snapshot(&self, path: &str) -> Result<Vec<u8>> {
    let path = self.path(path)?;
    self.root(&path, READ)?;
    self.disk(&path, 64 << 20)?.map(|v| v.0).ok_or("file not found".into())
  }
  fn read(&mut self, path: &Path) -> Result<Vec<u8>> {
    self.root(path, READ)?;
    if let Some(v) = self.edits.get(path) {
      return v.after.clone().ok_or("file removed".into());
    }
    let (bytes, _) = self.disk(path, MAX)?.ok_or("file not found")?;
    if self.reads.len() >= 10000 {
      return Err("too many files".into());
    }
    self.reads.entry(path.into()).or_insert_with(|| Sha256::digest(&bytes).into());
    Ok(bytes)
  }
  fn stat(&self, path: &Path) -> Result<Option<(bool, u64)>> {
    if self.dirs.contains(path) {
      return Ok(Some((true, 0)));
    }
    if let Some(v) = self.edits.get(path) {
      return Ok(v.after.as_ref().map(|v| (false, v.len() as u64)));
    }
    let (root, rel) = self.root(path, 0)?;
    if rel.as_os_str().is_empty() && root.dir.is_none() {
      return Ok(Some((true, 0)));
    }
    match open(root, rel, O::PATH) {
      Ok(f) => {
        let m = f.metadata().map_err(err)?;
        if m.is_dir() {
          Ok(Some((true, 0)))
        } else if m.is_file() && m.nlink() == 1 {
          Ok(Some((false, m.len())))
        } else {
          Err(DENIED.into())
        }
      }
      Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
      Err(e) => Err(err(e)),
    }
  }
  fn list(&self, path: &Path) -> Result<Vec<PathBuf>> {
    let (root, rel) = self.root(path, LIST)?;
    let mut entries = BTreeSet::new();
    if !self.dirs.contains(path) && root.dir.is_some() {
      let dir = open(root, rel, O::DIRECTORY).map_err(err)?;
      for (i, entry) in sys::Dir::read_from(&dir).map_err(err)?.enumerate() {
        if i >= 10002 {
          return Err("directory too large".into());
        }
        let entry = entry.map_err(err)?;
        let Ok(name) = entry.file_name().to_str() else { continue };
        if name == "." || name == ".." {
          continue;
        }
        let p = path.join(name);
        if self.stat(&p).ok().flatten().is_some() {
          entries.insert(p);
        }
      }
    }
    for p in self.dirs.iter().chain(self.edits.keys()) {
      if p.parent() == Some(path) && self.stat(p)?.is_some() {
        entries.insert(p.clone());
      }
    }
    Ok(entries.into_iter().collect())
  }
  fn mkdir(&mut self, path: &Path) -> Result<()> {
    self.root(path, CREATE)?;
    let mut todo = vec![];
    for p in path.ancestors() {
      match self.stat(p)? {
        Some((true, _)) => break,
        Some(_) => return Err("not a directory".into()),
        None => todo.push(p.to_owned()),
      }
    }
    if todo.len() + self.dirs.len() > 128 {
      return Err("too many directories".into());
    }
    self.dirs.extend(todo);
    Ok(())
  }
  fn stage(&mut self, path: &Path, after: Option<Vec<u8>>) -> Result<()> {
    let (root, rel) = self.root(path, 0)?;
    if rel.as_os_str().is_empty()
      || self.dirs.contains(path)
      || after.as_ref().is_some_and(|b| b.len() > MAX)
    {
      return Err("invalid target or file too large".into());
    }
    let exists = self.stat(path)?.is_some();
    let need = if after.is_none() {
      DELETE
    } else if exists {
      MODIFY
    } else {
      CREATE
    };
    if root.mask & need == 0 {
      return Err(DENIED.into());
    }
    if !exists && after.is_none() {
      return Err("file not found".into());
    }
    if !matches!(self.stat(path.parent().ok_or(DENIED)?)?, Some((true, _))) {
      return Err("parent directory missing".into());
    }
    let (before, mode) = if let Some(v) = self.edits.get(path) {
      (v.before.clone(), v.mode)
    } else {
      match self.disk(path, MAX)? {
        Some((b, m)) => (Some(b), m),
        None => (None, Mode::from_bits_truncate(0o600)),
      }
    };
    if self
      .reads
      .get(path)
      .is_some_and(|hash| before.as_ref().is_none_or(|b| Sha256::digest(b).as_slice() != hash))
    {
      return Err("file changed since read".into());
    }
    if before.is_some() && after.is_some() {
      self.root(path, MODIFY)?;
    }
    let size = |b: &Option<Vec<u8>>| b.as_ref().map_or(0, Vec::len);
    if self.edits.len() >= 128
      || self
        .edits
        .iter()
        .filter(|(p, _)| p.as_path() != path)
        .map(|(_, v)| size(&v.before) + size(&v.after))
        .sum::<usize>()
        + size(&before)
        + size(&after)
        > BUDGET
    {
      return Err("staging limit exceeded".into());
    }
    self.edits.insert(path.into(), Change { before, after, mode });
    Ok(())
  }
  fn search(&mut self, pattern: Option<&str>, opts: &Value) -> Result<Value> {
    let path = self.path(opts["path"].as_str().unwrap_or("."))?;
    self.root(&path, if pattern.is_some() { SEARCH | READ } else { LIST })?;
    let glob = opts["glob"]
      .as_str()
      .map(|g| {
        if g.len() > 512 || g.contains(['{', '}']) {
          return Err(invalid());
        }
        Ok(globset::Glob::new(g).map_err(err)?.compile_matcher())
      })
      .transpose()?;
    let matcher = pattern
      .map(|p| {
        if p.len() > 4096 {
          return Err(invalid());
        }
        let mut builder = grep_regex::RegexMatcherBuilder::new();
        builder
          .case_insensitive(opts["ignoreCase"] == true)
          .size_limit(2 << 20)
          .dfa_size_limit(2 << 20)
          .fixed_strings(opts["fixed"] == true);
        builder.build(p).map_err(err)
      })
      .transpose()?;
    let mut todo = vec![path.clone()];
    let mut out = vec![];
    let mut count = 0;
    let mut bytes = 0;
    let mut output = 0;
    let limit =
      opts["limit"].as_u64().unwrap_or(if matcher.is_some() { 200 } else { 2000 }).clamp(1, 5000)
        as usize;
    let context = opts["context"].as_u64().unwrap_or(0).min(10) as usize;
    while let Some(p) = todo.pop() {
      count += 1;
      if count > 10000 || p.components().count() > 64 {
        return Err("search limit exceeded".into());
      }
      let (dir, len) = self.stat(&p)?.ok_or("file not found")?;
      if dir {
        let children = self.list(&p)?;
        if todo.len() + children.len() + count > 10000 {
          return Err("search limit exceeded".into());
        }
        todo.extend(children.into_iter().rev());
        continue;
      }
      if glob.as_ref().is_some_and(|g| {
        !g.is_match(p.strip_prefix(&path).unwrap_or(&p))
          && !g.is_match(Path::new(p.file_name().unwrap_or_default()))
      }) {
        continue;
      }
      if let Some(matcher) = &matcher {
        if len > MAX as u64 {
          continue;
        }
        bytes += len;
        if bytes > 64 << 20 {
          return Err("search byte limit exceeded".into());
        }
        let data = self.read(&p)?;
        let Ok(text) = std::str::from_utf8(&data) else { continue };
        if data.contains(&0) {
          continue;
        }
        let mut matches = vec![];
        grep_searcher::Searcher::new()
          .search_slice(
            matcher,
            &data,
            grep_searcher::sinks::UTF8(|n, _| {
              matches.push(n as usize);
              Ok(matches.len() < limit)
            }),
          )
          .map_err(err)?;
        if matches.is_empty() {
          continue;
        }
        let mut matches = matches.into_iter().peekable();
        let mut end = 0;
        for (i, line) in text.lines().enumerate() {
          let n = i + 1;
          let next = matches.peek().copied().unwrap_or(usize::MAX);
          if n == next {
            matches.next();
            end = n + context
          }
          if end < n && next > n + context {
            if next == usize::MAX {
              break;
            }
            continue;
          }
          let text = &line[..line.floor_char_boundary(4096)];
          output += text.len() + p.as_os_str().len() + 48;
          out.push(json!({"path":p,"line":n,"text":text}));
          if out.len() >= limit || output >= 256 << 10 {
            break;
          }
        }
      } else {
        output += p.as_os_str().len();
        out.push(json!(p));
      }
      if out.len() >= limit || output >= 256 << 10 {
        break;
      }
    }
    Ok(Value::Array(out))
  }
  pub(super) fn request(&mut self, a: &Value) -> Result<Value> {
    let op = a[0].as_str().ok_or_else(invalid)?;
    match op {
      "mounts" => {
        let actions = [
          ("list", LIST),
          ("search", SEARCH),
          ("read", READ),
          ("create", CREATE),
          ("modify", MODIFY),
          ("delete", DELETE),
        ];
        let mounts = self.roots.iter().map(|(name,r)|{
          let permissions = actions.iter().filter_map(|(k,b)|(r.mask&b!=0).then_some(k)).collect::<Vec<_>>();
          json!({"path":name,"permissions":permissions,"host":name.starts_with("/allowed").then_some(&r.path),"available":r.dir.is_some()})
        }).collect();
        return Ok(Value::Array(mounts));
      }
      "diff" => return Ok(self.summary(true)),
      "rg" => return self.search(Some(a[1].as_str().ok_or_else(invalid)?), &a[2]),
      "files" => return self.search(None, &a[2]),
      _ => {}
    }
    let p =
      self.path(a[1].as_str().or_else(|| (op == "list").then_some(".")).ok_or_else(invalid)?)?;
    match op {
      "list" => {
        let mut entries = vec![];
        for path in self.list(&p)? {
          if let Some((dir, size)) = self.stat(&path)? {
            let name = path.file_name().unwrap_or_default().to_string_lossy();
            entries.push(
              json!({"name":name,"path":path,"type":if dir{"directory"}else{"file"},"size":size}),
            );
          }
        }
        return Ok(Value::Array(entries));
      }
      "stat" | "exists" => {
        self.root(&p, LIST)?;
        let info = self.stat(&p)?;
        return Ok(if op == "exists" {
          json!(info.is_some())
        } else {
          json!(info.map(
            |(dir, size)| json!({"path":p,"type":if dir{"directory"}else{"file"},"size":size})
          ))
        });
      }
      "read" => return Ok(json!(String::from_utf8(self.read(&p)?).map_err(err)?)),
      "readBytes" => {
        let b = self.read(&p)?;
        if b.len() > 256 << 10 {
          return Err("binary bridge limit: 256 KiB".into());
        }
        return Ok(json!(b));
      }
      "write" | "append" | "writeBytes" => {
        let mut b =
          if op == "append" && self.stat(&p)?.is_some() { self.read(&p)? } else { vec![] };
        if op == "writeBytes" {
          let array = a[2].as_array().ok_or_else(invalid)?;
          if array.len() > 256 << 10 {
            return Err("binary bridge limit: 256 KiB".into());
          }
          for x in array {
            b.push(x.as_u64().and_then(|v| u8::try_from(v).ok()).ok_or_else(invalid)?)
          }
        } else {
          b.extend_from_slice(a[2].as_str().ok_or_else(invalid)?.as_bytes())
        }
        self.stage(&p, Some(b))?;
      }
      "mkdir" => self.mkdir(&p)?,
      "remove" => self.stage(&p, None)?,
      "copy" | "move" => {
        let dst = self.path(a[2].as_str().ok_or_else(invalid)?)?;
        let bytes = self.read(&p)?;
        if dst != p {
          let old = self.edits.get(&dst).cloned();
          self.stage(&dst, Some(bytes))?;
          if op == "move"
            && let Err(e) = self.stage(&p, None)
          {
            self.edits.remove(&dst);
            if let Some(old) = old {
              self.edits.insert(dst, old);
            }
            return Err(e);
          }
        }
      }
      _ => return Err(invalid()),
    }
    Ok(Value::Null)
  }
  pub(super) fn summary(&self, diffs: bool) -> Value {
    let mut remaining = if diffs { 32768 } else { 0 };
    let mut edits = vec![];
    for (path, c) in &self.edits {
      let readable = self.root(path, READ).is_ok();
      if c.before == c.after && (readable || c.before.is_none()) {
        continue;
      }
      let a = c.before.as_deref().unwrap_or_default();
      let b = c.after.as_deref().unwrap_or_default();
      let text = readable
        .then(|| std::str::from_utf8(a).ok().zip(std::str::from_utf8(b).ok()))
        .flatten()
        .filter(|_| !a.contains(&0) && !b.contains(&0));
      let diff = text.and_then(|(a, b)| {
        if remaining == 0 || a.len() + b.len() > 128 << 10 {
          return None;
        }
        let mut s = crate::task::text_diff(path, a, b);
        s.truncate(s.floor_char_boundary(remaining));
        remaining -= s.len();
        Some(s)
      });
      edits.push(json!({"status":"complete","changed":true,"path":path,"binary":text.is_none(),"diff":diff,"operation":if c.before.is_none(){"create"}else if c.after.is_none(){"delete"}else{"modify"}}));
    }
    Value::Array(edits)
  }
  fn parent(&self, path: &Path) -> Result<File> {
    let (r, rel) = self.root(path, 0)?;
    open(r, rel.parent().ok_or(DENIED)?, O::DIRECTORY).map_err(err)
  }
  pub(super) fn commit(&self) -> Result<()> {
    // Serialize script commits, preflight every touched file, and publish each
    // replacement by rename. Other processes can still edit host files concurrently.
    static LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());
    let _guard = LOCK.lock().map_err(err)?;
    for (path, c) in &self.edits {
      if self.disk(path, MAX)?.map(|v| v.0) != c.before {
        return Err(format!("file changed: {}", path.display()));
      }
    }
    let mut created = vec![];
    let mut temps = vec![];
    let result = (|| {
      for dir in &self.dirs {
        let parent = self.parent(dir)?;
        let name = dir.file_name().ok_or(DENIED)?;
        sys::mkdirat(&parent, name, Mode::from_bits_truncate(0o700)).map_err(err)?;
        created.push((parent, name));
      }
      for (path, c) in &self.edits {
        if c.before == c.after {
          continue;
        }
        let parent = self.parent(path)?;
        let name = path.file_name().ok_or(DENIED)?;
        let tmp = format!(".wish-{}", uuid::Uuid::new_v4());
        if let Some(b) = &c.after {
          let mut f = File::from(
            sys::openat(
              &parent,
              tmp.as_str(),
              O::CREATE | O::EXCL | O::WRONLY | O::CLOEXEC,
              c.mode,
            )
            .map_err(err)?,
          );
          if let Err(e) = f.write_all(b) {
            let _ = sys::unlinkat(&parent, tmp.as_str(), sys::AtFlags::empty());
            return Err(err(e));
          }
        }
        temps.push((parent, tmp, name, c));
      }
      for (parent, tmp, name, c) in &temps {
        if c.after.is_none() {
          sys::unlinkat(parent, *name, sys::AtFlags::empty())
        } else {
          sys::renameat_with(
            parent,
            tmp.as_str(),
            parent,
            *name,
            if c.before.is_none() {
              sys::RenameFlags::NOREPLACE
            } else {
              sys::RenameFlags::empty()
            },
          )
        }
        .map_err(|e| format!("commit may be partial: {e}"))?;
      }
      Ok(())
    })();
    if result.is_err() {
      for (parent, tmp, _, c) in temps {
        if c.after.is_some() {
          let _ = sys::unlinkat(parent, tmp.as_str(), sys::AtFlags::empty());
        }
      }
      for (parent, name) in created.into_iter().rev() {
        let _ = sys::unlinkat(parent, name, sys::AtFlags::REMOVEDIR);
      }
    }
    result
  }
}
