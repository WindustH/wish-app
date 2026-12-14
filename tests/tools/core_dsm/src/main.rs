//! Rust syntax front end. Resolution and graph projections live in report.py.
use proc_macro2::Span;
use std::{
  env, fs,
  path::{Path, PathBuf},
};
use syn::{
  Item, Path as RustPath, UseTree, Visibility,
  spanned::Spanned,
  visit::{self, Visit},
};

struct Scan<'a> {
  file: &'a str,
  module: Vec<String>,
  children: Vec<(String, Span)>,
  in_block: usize,
}
impl Scan<'_> {
  fn emit(&self, span: Span, kind: &str, path: &str, binding: &str) {
    println!(
      "{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}",
      self.file,
      span.start().line,
      span.start().column + 1,
      kind,
      self.module.join("::"),
      path,
      binding,
      self.in_block
    );
  }
  fn imports(&self, tree: &UseTree, prefix: &mut Vec<String>, absolute: &str, kind: &str) {
    match tree {
      UseTree::Path(node) => {
        prefix.push(node.ident.to_string());
        self.imports(&node.tree, prefix, absolute, kind);
        prefix.pop();
      }
      UseTree::Group(node) => {
        for branch in &node.items {
          self.imports(branch, prefix, absolute, kind);
        }
      }
      UseTree::Name(node) => self.leaf(
        prefix,
        &node.ident.to_string(),
        None,
        absolute,
        kind,
        node.span(),
      ),
      UseTree::Rename(node) => self.leaf(
        prefix,
        &node.ident.to_string(),
        Some(node.rename.to_string()),
        absolute,
        kind,
        node.span(),
      ),
      UseTree::Glob(node) => self.leaf(prefix, "*", None, absolute, kind, node.span()),
    }
  }
  fn leaf(
    &self,
    prefix: &[String],
    ident: &str,
    rename: Option<String>,
    absolute: &str,
    kind: &str,
    span: Span,
  ) {
    let mut path = prefix.to_vec();
    // `use foo::{self as bar}` binds the module, not an item named `self`.
    if ident != "self" || path.is_empty() {
      path.push(ident.into());
    }
    let binding = rename.as_deref().unwrap_or(path.last().unwrap());
    self.emit(
      span,
      kind,
      &format!("{absolute}{}", path.join("::")),
      binding,
    );
  }
  fn path(&mut self, path: &RustPath, kind: &str) {
    let parts: Vec<_> = path
      .segments
      .iter()
      .map(|segment| segment.ident.to_string())
      .collect();
    let absolute = if path.leading_colon.is_some() {
      "::"
    } else {
      ""
    };
    self.emit(
      path.span(),
      kind,
      &format!("{absolute}{}", parts.join("::")),
      "",
    );
    // Keep visiting nested generic arguments; a type can contain other references.
    visit::visit_path(self, path);
  }
}
impl<'ast> Visit<'ast> for Scan<'_> {
  fn visit_item(&mut self, item: &'ast Item) {
    let name = match item {
      Item::Const(x) => Some(&x.ident),
      Item::Enum(x) => Some(&x.ident),
      Item::Fn(x) => Some(&x.sig.ident),
      Item::Macro(x) => x.ident.as_ref(),
      Item::Static(x) => Some(&x.ident),
      Item::Struct(x) => Some(&x.ident),
      Item::Trait(x) => Some(&x.ident),
      Item::TraitAlias(x) => Some(&x.ident),
      Item::Type(x) => Some(&x.ident),
      Item::Union(x) => Some(&x.ident),
      Item::Verbatim(_) => panic!("unparsed item in {}", self.file),
      _ => None,
    };
    if let Some(name) = name {
      self.emit(name.span(), "symbol", &name.to_string(), "");
    }
    visit::visit_item(self, item);
  }
  fn visit_item_use(&mut self, item: &'ast syn::ItemUse) {
    let kind = if matches!(item.vis, Visibility::Inherited) {
      "import"
    } else {
      "reexport"
    };
    let absolute = if item.leading_colon.is_some() {
      "::"
    } else {
      ""
    };
    self.imports(&item.tree, &mut Vec::new(), absolute, kind);
  }
  fn visit_item_mod(&mut self, item: &'ast syn::ItemMod) {
    // Unit tests live outside src/. Only skip an unconditional test gate;
    // production and mixed cfg branches must still pass the path checks below.
    if item.attrs.iter().any(|attr| {
      attr.path().is_ident("cfg") && attr.parse_args::<syn::Ident>().is_ok_and(|id| id == "test")
    }) {
      return;
    }
    let name = item.ident.to_string();
    assert!(
      self.in_block == 0,
      "unsupported local module in {}: {name}",
      self.file
    );
    assert!(!item.attrs.iter().any(|a| a.path().is_ident("path") || (a.path().is_ident("cfg_attr") && cfg_path_change(a))), "unsupported alternate path in {}: {name}", self.file);
    if let Some((_, items)) = &item.content {
      self.emit(item.ident.span(), "ownership", &name, "");
      self.module.push(name);
      self.emit(item.ident.span(), "inline-module", "", "");
      let before = self.children.len();
      for nested in items {
        self.visit_item(nested);
      }
      assert_eq!(
        self.children.len(),
        before,
        "out-of-line module nested in inline module in {}",
        self.file
      );
      self.module.pop();
    } else {
      self.emit(item.ident.span(), "ownership", &name, "");
      assert!(
        !self.children.iter().any(|(n, _)| n == &name),
        "duplicate child in {}: {name}",
        self.file
      );
      self.children.push((name, item.ident.span()));
    }
  }
  fn visit_block(&mut self, node: &'ast syn::Block) {
    self.in_block += 1;
    visit::visit_block(self, node);
    self.in_block -= 1;
  }
  fn visit_type_param(&mut self, node: &'ast syn::TypeParam) {
    self.emit(
      node.ident.span(),
      "type-shadow",
      &node.ident.to_string(),
      "",
    );
    visit::visit_type_param(self, node);
  }
  fn visit_pat_ident(&mut self, node: &'ast syn::PatIdent) {
    self.emit(
      node.ident.span(),
      "value-shadow",
      &node.ident.to_string(),
      "",
    );
    visit::visit_pat_ident(self, node);
  }
  fn visit_type_path(&mut self, node: &'ast syn::TypePath) {
    if let Some(qself) = &node.qself {
      self.visit_qself(qself);
    }
    self.path(&node.path, "type");
  }
  fn visit_trait_bound(&mut self, node: &'ast syn::TraitBound) {
    if let Some(lifetimes) = &node.lifetimes {
      self.visit_bound_lifetimes(lifetimes);
    }
    self.path(&node.path, "type");
  }
  fn visit_expr_path(&mut self, node: &'ast syn::ExprPath) {
    if let Some(qself) = &node.qself {
      self.visit_qself(qself);
    }
    self.path(&node.path, "call-or-value");
  }
  fn visit_expr_struct(&mut self, node: &'ast syn::ExprStruct) {
    if let Some(qself) = &node.qself {
      self.visit_qself(qself);
    }
    self.path(&node.path, "call-or-value");
    for field in &node.fields {
      self.visit_field_value(field);
    }
    if let Some(expr) = &node.rest {
      self.visit_expr(expr);
    }
  }
  fn visit_path(&mut self, path: &'ast RustPath) {
    self.path(path, "unknown");
  }
  fn visit_macro(&mut self, node: &'ast syn::Macro) {
    self.path(&node.path, "macro");
  }
  fn visit_visibility(&mut self, _: &'ast Visibility) {}
  fn visit_attribute(&mut self, _: &'ast syn::Attribute) {}
}
fn cfg_path_change(attr: &syn::Attribute) -> bool {
  if let syn::Meta::List(item) = &attr.meta {
    item
      .tokens
      .to_string()
      .split_whitespace()
      .any(|word| word == "path")
  } else {
    false
  }
}
fn scan(root: &Path, file: PathBuf, module: Vec<String>) {
  let source = fs::read_to_string(root.join(&file)).unwrap();
  let parsed = syn::parse_file(&source).unwrap_or_else(|e| panic!("{}: {e}", file.display()));
  let file = file
    .to_str()
    .unwrap()
    .replace(std::path::MAIN_SEPARATOR, "/");
  let mut visitor = Scan {
    file: &file,
    module: module.clone(),
    children: Vec::new(),
    in_block: 0,
  };
  visitor.emit(Span::call_site(), "module", "", "");
  for item in &parsed.items {
    visitor.visit_item(item);
  }
  for (child, span) in visitor.children {
    let mut module = module.clone();
    module.push(child);
    let path: PathBuf = module.iter().collect();
    let candidates = [path.with_extension("rs"), path.join("mod.rs")];
    let mut hits = candidates.into_iter().filter(|p| root.join(p).is_file());
    let file = hits.next().unwrap_or_else(|| {
      panic!(
        "no out-of-line module: {path:?} at {}:{}",
        visitor.file,
        span.start().line
      )
    });
    assert!(hits.next().is_none(), "ambiguous module: {path:?}");
    scan(root, file, module);
  }
}
fn main() {
  let root = PathBuf::from(
    env::args_os()
      .nth(1)
      .expect("usage: wish-dsm-extract SRC_DIR"),
  );
  scan(&root, "main.rs".into(), vec![]);
}
