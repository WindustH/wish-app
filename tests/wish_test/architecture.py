"""Single source of backend dependency and HTTP delegation rules."""
import re
from pathlib import Path

rules = {
    # The runtime may expose provider capabilities and typed records, not select Wish policy.
    "executor": (r"\bmod\s+compaction\b", r"\b(?:trigger_tokens|segment_tokens|StandbySummarizer|CompactionReason)\b"),
    "extensions/shared": (r"crate::extensions::(?!shared::)[a-z_]+::",),
    "extensions": (r"crate::(?:application|server|session|executor|tool|extension_host|storage)::",),
    "extension_host": (r"crate::extensions::(?!(?:shared|image_runtime|image_registry|read_registry)::)[a-z_]+::",),
    "application": (r"crate::extensions::(?!(?:catalog|invocation|package|shared|image_runtime)::)[a-z_]+::",),
    "client": (r"crate::extensions::",),
    "protocol": (r"crate::extensions::",),
    "task": (r"crate::(?:executor|session|tool)::",),
    "tool": (r"crate::executor::", r"\bexecutor::\{", r"crate::extensions::(?!shared::)[a-z_]+::"),
    "storage": (r"crate::(?:application|server|session|executor)::",),
}

LOWER_LAYERS = {'executor': ('application', 'server', 'compaction'), 'compaction': ('application', 'server', 'client', 'axum'), 'application': ('server', 'axum'), 'task': ('server', 'application', 'axum'), 'storage': ('server', 'application', 'session', 'executor', 'protocol', 'axum'), 'protocol': ('server', 'application', 'storage', 'executor', 'axum')}
HTTP_HANDLERS = {'filesystem mutation': '\\b(?:std|tokio)::fs::(?:remove_file|remove_dir_all|write|rename|create_dir_all)\\s*\\(', 'SQL execution': '\\brusqlite\\s*::', 'storage access': '\\bapp\\s*\\.\\s*(?:storage|management|data_dir)\\b', 'session mutation': '\\b(?:slot|session)\\s*\\.\\s*(?:lock_idle|prune_history|sender)\\b', 'upstream calls': '\\.client\\s*\\.\\s*(?:call|count_tokens|compact_upstream|get_account_state)\\s*\\('}

def _use_paths(source):
    """Flatten Rust use groups for the file-specific boundaries below."""
    for tree in re.findall(r"\buse\s+([^;]+);", source):
        prefix, groups = [], []
        for token in re.findall(r"\bas\s+(?:r#)?\w+|(?:r#)?\w+|[{},*]", tree):
            if token == "{":
                groups.append(len(prefix))
            elif token in (",", "}"):
                if len(prefix) > (groups[-1] if groups else 0):
                    yield tuple(prefix)
                if token == "}":
                    if not groups:
                        break
                    groups.pop()
                del prefix[groups[-1] if groups else 0:]
            elif not re.match(r"as\s", token):
                prefix.append(token.removeprefix("r#"))
        if prefix:
            yield tuple(prefix)


def _imports_sibling_module(source, namespace, module):
    if re.search(rf"\b(?:crate\s*::\s*{namespace}|super)\s*::\s*{module}\b", source):
        return True
    return any(path[:3] == ("crate", namespace, module) or path[:2] == ("super", module)
               for path in _use_paths(source))


def check_architecture(core: Path):
    if (core / "protocol/src/protocol").is_dir():
        from .paths import APP
        if not (APP / "src/application").is_dir():
            return [f"Wish App source not found: {APP}"]
        return [error for root in (core / "src", core / "protocol/src", APP / "src")
                for error in _check_root(root)]
    # Single-root synthetic dependency fixtures.
    if not (core / "src/protocol").is_dir():
        return [f"Wish source not found: {core / 'src'}"]
    return _check_root(core / "src")


def _check_root(root: Path):
    errors = []
    for module in sorted(set(rules) | set(LOWER_LAYERS)):
        for path in [root / (module + ".rs"), *sorted((root / module).rglob("*.rs"))]:
            if not path.is_file():
                continue
            source = re.sub(r"(?m)//.*$", "", path.read_text())
            imports = re.findall(r"\buse\s+([^;]+);", source)
            for pattern in rules.get(module, ()):
                if re.search(pattern, source):
                    errors.append(f"{path.relative_to(root)} crosses {module}: {pattern}")
            for dependency in LOWER_LAYERS.get(module, ()):
                direct = rf"\b{dependency}\s*::" if dependency == "axum" else rf"\bcrate\s*::\s*{dependency}\s*::"
                grouped = any(imported.lstrip().startswith("crate::") and re.search(rf"\b{dependency}\s*(?:::|[,}}])", imported) for imported in imports)
                if re.search(direct, source) or grouped:
                    errors.append(f"{path.relative_to(root)} imports forbidden {dependency}")
    aliases = root / "application/env_aliases.rs"
    if aliases.is_file():
        source = re.sub(r"(?m)//.*$", "", aliases.read_text())
        if _imports_sibling_module(source, "application", "session"):
            errors.append("application/env_aliases.rs imports forbidden application session runtime")
    for name in ("config", "instructions"):
        path = root / f"application/{name}.rs"
        if path.is_file() and _imports_sibling_module(re.sub(r"(?m)//.*$", "", path.read_text()), "application", "session"):
            errors.append(f"application/{name}.rs must import capability settings from their definition, not the session facade")
    pool = root / "application/account_pool.rs"
    if pool.is_file() and _imports_sibling_module(re.sub(r"(?m)//.*$", "", pool.read_text()), "application", "provider"):
        errors.append("application/account_pool.rs must not depend on the concrete model provider")
    resources = root / "storage/resources.rs"
    if resources.is_file() and _imports_sibling_module(re.sub(r"(?m)//.*$", "", resources.read_text()), "storage", "media"):
        errors.append("storage/resources.rs must not take MIME detection from the artifact publisher")
    for path in sorted((root / "server/http").rglob("*.rs")):
        source = re.sub(r"(?m)//.*$", "", path.read_text())
        for operation, pattern in HTTP_HANDLERS.items():
            if re.search(pattern, source):
                errors.append(f"{path.relative_to(root)} bypasses application: {operation}")
    return errors
