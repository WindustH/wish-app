//! The portable file is a forest in parent-before-child order. Branches refer to the
//! exact option text, never an ordinal that a later insertion could silently retarget.
use super::{Error, invalid};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap, HashSet};

pub const FORMAT: &str = "wish.elicit/1";
const SPECIAL: [&str; 4] = ["uncertain", "indifferent", "none_of_these", "custom"];
#[derive(Clone, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Question {
  pub id: String,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub parent: Option<String>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub when: Option<String>,
  #[serde(default, skip_serializing_if = "String::is_empty")]
  pub topic: String,
  pub question: String,
  pub options: Vec<String>,
}
// Keep the original single-choice wire representation for old documents.
#[derive(Clone, Deserialize, Serialize, PartialEq, Eq)]
#[serde(untagged)]
pub enum Selection {
  One(String),
  Many(Vec<String>),
}
impl Selection {
  fn choices(&self) -> &[String] {
    match self {
      Self::One(choice) => std::slice::from_ref(choice),
      Self::Many(choices) => choices,
    }
  }
}
#[derive(Clone, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Answer {
  pub kind: String,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub selected: Option<Selection>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub question: Option<String>,
  #[serde(default, skip_serializing_if = "Option::is_none")]
  pub note: Option<String>,
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Decision {
  pub id: String,
  pub answer: Option<Answer>,
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Change {
  pub revision: u64,
  pub decisions: Vec<Decision>,
}
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Document {
  pub format: String,
  pub id: uuid::Uuid,
  pub title: String,
  pub revision: u64,
  pub nodes: Vec<Question>,
  pub history: Vec<Change>,
}
fn text(value: &str, limit: usize) -> bool {
  !value.trim().is_empty() && value.len() <= limit && !value.contains('\0')
}
impl Question {
  fn validate(&self, seen: &HashMap<&str, &Question>) -> Result<(), Error> {
    if !text(&self.id, 64)
      || !self.id.bytes().all(|c| c.is_ascii_alphanumeric() || b"_-".contains(&c))
      || seen.contains_key(self.id.as_str())
    {
      return Err(invalid("duplicate or invalid question id"));
    }
    if !text(&self.question, 2400)
      || self.topic.len() > 240
      || !(2..=8).contains(&self.options.len())
      || self
        .options
        .iter()
        .any(|o| !text(o, 1200) || SPECIAL.contains(&o.as_str()) || o.trim() != o)
      || self.options.iter().collect::<HashSet<_>>().len() != self.options.len()
    {
      return Err(invalid(format!("{}: need a question and 2–8 distinct options", self.id)));
    }
    match (&self.parent, &self.when) {
      (None, None) => Ok(()),
      (Some(p), Some(w))
        if seen
          .get(p.as_str())
          .is_some_and(|q| q.options.contains(w) || SPECIAL.contains(&w.as_str())) =>
      {
        Ok(())
      }
      _ => Err(invalid(format!(
        "{}: parent must precede child; when must match a parent option or special answer",
        self.id
      ))),
    }
  }
  fn check(&self, a: &Answer) -> Result<(), Error> {
    let valid = match a.kind.as_str() {
      "preference" => a.selected.as_ref().is_some_and(|s| {
        let values = s.choices();
        !values.is_empty()
          && values.len() <= self.options.len()
          && values.iter().all(|v| self.options.contains(v))
          && values.iter().collect::<HashSet<_>>().len() == values.len()
      }),
      "custom" => a.selected.is_none() && a.note.is_some(),
      kind => SPECIAL.contains(&kind) && a.selected.is_none(),
    };
    if !valid
      || a.question.as_ref().is_some_and(|q| !text(q, 2400))
      || a.note.as_ref().is_some_and(|s| !text(s, 4000))
    {
      return Err(invalid("invalid answer or option"));
    }
    Ok(())
  }
}
impl Document {
  pub fn new(title: String, nodes: Vec<Question>) -> Self {
    Self {
      format: FORMAT.into(),
      id: uuid::Uuid::new_v4(),
      title,
      revision: 1,
      nodes,
      history: vec![],
    }
  }
  pub fn validate(&self) -> Result<(), Error> {
    if self.format != FORMAT
      || self.revision == 0
      || self.revision >= (1 << 52)
      || !text(&self.title, 240)
      || self.title.chars().any(char::is_control)
      || self.nodes.len() > 4096
      || self.history.len() > 20000
    {
      return Err(invalid("invalid elicit file or size limit exceeded"));
    }
    let mut seen = HashMap::new();
    for n in &self.nodes {
      n.validate(&seen)?;
      seen.insert(n.id.as_str(), n);
    }
    let mut prev = 0;
    for h in &self.history {
      if h.revision <= prev || h.revision > self.revision {
        return Err(invalid("invalid history order"));
      }
      prev = h.revision;
      for d in &h.decisions {
        let q = seen.get(d.id.as_str()).ok_or_else(|| invalid("missing question"))?;
        if let Some(a) = &d.answer {
          q.check(a)?
        }
      }
    }
    Ok(())
  }
  pub fn answers(&self, at: u64) -> BTreeMap<&str, &Answer> {
    let mut m = BTreeMap::new();
    for h in self.history.iter().take_while(|h| h.revision <= at) {
      for d in &h.decisions {
        if let Some(a) = &d.answer {
          m.insert(d.id.as_str(), a);
        } else {
          m.remove(d.id.as_str());
        }
      }
    }
    m
  }
  // An edit of the premise makes dependent old branches dormant, never deleted.
  pub fn active(&self, at: u64) -> Vec<(&Question, Option<&Answer>)> {
    let answers = self.answers(at);
    let mut edges: HashMap<&str, &[String]> = HashMap::new();
    let mut result = vec![];
    for n in &self.nodes {
      if let Some(p) = &n.parent
        && !edges
          .get(p.as_str())
          .is_some_and(|choices| n.when.as_ref().is_some_and(|when| choices.contains(when)))
      {
        continue;
      }
      let answer = answers.get(n.id.as_str()).copied();
      if let Some(a) = answer
        && a.question.as_ref().is_none_or(|q| q == &n.question)
      {
        edges.insert(
          n.id.as_str(),
          a.selected
            .as_ref()
            .map(Selection::choices)
            .unwrap_or_else(|| std::slice::from_ref(&a.kind)),
        );
      }
      result.push((n, answer));
    }
    result
  }
  pub fn summary(&self) -> Value {
    let active = self.active(self.revision);
    json!({"id":self.id,"title":self.title,"revision":self.revision,"total":self.nodes.len(),"active":active.len(),"answered":active.iter().filter(|(_,a)|a.is_some()).count()})
  }
  pub fn decide(&mut self, decisions: Vec<Decision>) -> Result<(), Error> {
    if decisions.is_empty() || decisions.len() > 64 {
      return Err(invalid("provide 1–64 decisions"));
    }
    for d in decisions {
      let active = self.active(self.revision);
      let (q, _) = active
        .iter()
        .find(|(q, _)| q.id == d.id)
        .ok_or_else(|| invalid("question is not on the active path"))?;
      if let Some(a) = &d.answer {
        q.check(a)?
      }
      self.revision += 1;
      self.history.push(Change { revision: self.revision, decisions: vec![d] });
    }
    Ok(())
  }
  pub fn restore(&mut self, at: u64) -> Result<(), Error> {
    if at == 0 || at >= self.revision {
      return Err(invalid("invalid revision"));
    }
    let before = self.answers(at);
    let now = self.answers(self.revision);
    let decisions = self
      .nodes
      .iter()
      .filter_map(|q| {
        let old = before.get(q.id.as_str());
        (old != now.get(q.id.as_str()))
          .then(|| Decision { id: q.id.clone(), answer: old.copied().cloned() })
      })
      .collect();
    self.revision += 1;
    self.history.push(Change { revision: self.revision, decisions });
    Ok(())
  }
  pub fn plan(&mut self, nodes: Vec<Question>, remove: Vec<String>) -> Result<(), Error> {
    if nodes.is_empty() && remove.is_empty() {
      return Err(invalid("empty plan"));
    }
    // Freeze ancestors too: reparenting a question changes what the user's answer meant.
    let mut fixed: HashSet<_> =
      self.history.iter().flat_map(|h| h.decisions.iter().map(|d| d.id.clone())).collect();
    for n in self.nodes.iter().rev() {
      if fixed.contains(&n.id)
        && let Some(p) = &n.parent
      {
        fixed.insert(p.clone());
      }
    }
    let mut touched = HashSet::new();
    for id in remove.iter().chain(nodes.iter().map(|n| &n.id)) {
      if fixed.contains(id) || !touched.insert(id) {
        return Err(invalid("duplicate change or attempt to rewrite a user's decision path"));
      }
    }
    self.nodes.retain(|n| !remove.contains(&n.id));
    for n in nodes {
      if let Some(old) = self.nodes.iter_mut().find(|q| q.id == n.id) {
        *old = n
      } else {
        self.nodes.push(n)
      }
    }
    self.revision += 1;
    self.validate()
  }
}
