#!/usr/bin/env python3
"""
repowiki — a local, private Code Wiki.

Google Code Wiki, but for repos that never leave your machine.
Generates a structured, navigable, regenerating wiki for any local git
repository, using Claude Code headless mode (`claude -p`) as the
documentation agent. Zero dependencies beyond Python 3.10+ and git.

Commands:
  repowiki init                 create .repowiki/config.json
  repowiki generate [--full]    (re)generate stale wiki pages
  repowiki status               show which modules are stale
  repowiki serve [--port N]     serve the wiki + source browser
  repowiki export [--zip]       standalone offline single-file wiki
  repowiki chat "question"      ask a question grounded in the wiki
  repowiki hook                 install a git post-commit hook

Backends (config "backend"):
  claude          Claude Code headless, agentic: Claude explores the module
                  itself with Read/Glob/Grep. Best quality, scales to huge
                  repos. Requires `claude` on PATH.
  claude-context  Claude Code headless, but file contents are inlined into
                  the prompt (no tool use). Faster for small repos.
  api             Anthropic Messages API (needs ANTHROPIC_API_KEY),
                  contents inlined.
  mock            Placeholder output; for testing the pipeline.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures as cf
import fnmatch
import hashlib
import html
import http.server
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

# --------------------------------------------------------------------------
# Config & state
# --------------------------------------------------------------------------

WIKI_DIR = ".repowiki"

DEFAULT_CONFIG = {
    "backend": "claude",                 # claude | claude-context | api | mock
    "model": "sonnet",                   # model name/alias passed to backend
    "workers": 4,                        # parallel module generations
    "max_module_files": 60,              # split dirs bigger than this
    "max_context_bytes": 90_000,         # per-module inlined content budget
    "exclude": [
        "*.lock", "*.min.js", "*.map", "*.svg", "*.png", "*.jpg", "*.jpeg",
        "*.gif", "*.ico", "*.woff*", "*.ttf", "*.pdf", "*.zip", "*.jar",
        "*.class", "*.pyc", "node_modules/*", "target/*", "dist/*",
        "build/*", ".git/*", WIKI_DIR + "/*", "vendor/*", "*.snap",
        # AI coding-assistant configuration: tooling around the repo, not the
        # repo itself. Documenting it dilutes the wiki.
        ".claude/*", ".cursor/*", ".cursorrules", ".aider*", ".windsurf/*",
        ".continue/*", ".codeium/*", ".gemini/*", ".goose/*", ".roo/*",
        ".github/copilot-*", "CLAUDE.md", "AGENTS.md", "GEMINI.md",
        ".mcp.json",
    ],
    "include": [],                       # if non-empty, only these globs
    "modules": [],                       # explicit {name, include, exclude?}
    "claude_args": [],                   # extra args for `claude -p`
    "timeout_seconds": 900,
    "source_link": "local",              # local = served source browser
}

TEXTLIKE_HINT = re.compile(
    r"\.(rs|scala|sc|sbt|java|kt|py|ts|tsx|js|jsx|mjs|elm|go|rb|c|h|cpp|hpp|"
    r"cs|swift|php|sql|sh|bash|zsh|toml|yaml|yml|json|jsonc|xml|html|css|"
    r"scss|md|txt|cfg|ini|conf|proto|graphql|tf|dockerfile|makefile|gradle|"
    r"properties|env\.example|gitignore|editorconfig)$", re.I)

def repo_root(start: Path) -> Path:
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                             cwd=start, capture_output=True, text=True, check=True)
        return Path(out.stdout.strip())
    except Exception:
        return start.resolve()

def load_config(root: Path) -> dict:
    p = root / WIKI_DIR / "config.json"
    cfg = dict(DEFAULT_CONFIG)
    if p.exists():
        cfg.update(json.loads(p.read_text()))
    return cfg

def load_state(root: Path) -> dict:
    p = root / WIKI_DIR / "state.json"
    if p.exists():
        return json.loads(p.read_text())
    return {"modules": {}}

def save_state(root: Path, state: dict) -> None:
    (root / WIKI_DIR).mkdir(exist_ok=True)
    (root / WIKI_DIR / "state.json").write_text(json.dumps(state, indent=2))

# --------------------------------------------------------------------------
# File discovery & module grouping
# --------------------------------------------------------------------------

def list_files(root: Path, cfg: dict) -> list[str]:
    try:
        out = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True,
                             text=True, check=True)
        files = [f for f in out.stdout.splitlines() if f.strip()]
    except Exception:
        files = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in
                           (".git", "node_modules", "target", "dist", WIKI_DIR)]
            for fn in filenames:
                files.append(str((Path(dirpath) / fn).relative_to(root)))

    def excluded(f: str) -> bool:
        if cfg["include"]:
            if not any(fnmatch.fnmatch(f, g) for g in cfg["include"]):
                return True
        return any(fnmatch.fnmatch(f, g) or fnmatch.fnmatch(Path(f).name, g)
                   for g in cfg["exclude"])

    return sorted(f for f in files if not excluded(f))

def looks_texty(path: str) -> bool:
    name = Path(path).name.lower()
    return bool(TEXTLIKE_HINT.search(name)) or "." not in name

@dataclass
class Module:
    name: str          # e.g. "services/billing"
    files: list[str] = field(default_factory=list)
    _page_id: str | None = None

    @property
    def page_id(self) -> str:
        return self._page_id or (
            re.sub(r"[^a-zA-Z0-9_-]+", "-", self.name).strip("-") or "root")

def group_modules(files: list[str], max_files: int) -> list[Module]:
    """Group files into directory modules, preserving useful top-level structure."""
    modules: list[Module] = []

    def add_chunks(name: str, fs: list[str]) -> None:
        chunks = [fs[i:i + max_files] for i in range(0, len(fs), max_files)]
        for i, chunk in enumerate(chunks, 1):
            label = name if len(chunks) == 1 else f"{name} [part {i}]"
            modules.append(Module(label, chunk))

    def bucket(prefix: str, fs: list[str], split_top: bool = False) -> None:
        direct, subdirs = [], {}
        plen = len(prefix)
        for f in fs:
            rest = f[plen:]
            if "/" in rest:
                d = rest.split("/", 1)[0]
                subdirs.setdefault(d, []).append(f)
            else:
                direct.append(f)
        name = prefix.rstrip("/") or "(root)"
        # Keep top-level packages visible even in small repositories. Below
        # that level, retain compact directory buckets up to the configured cap.
        if len(fs) <= max_files and not split_top:
            modules.append(Module(name, fs))
            return
        if direct:
            add_chunks(name, direct)
        for d, sub in sorted(subdirs.items()):
            bucket(prefix + d + "/", sub)

    bucket("", files, split_top=any("/" in f for f in files))
    return ensure_unique_page_ids([m for m in modules if m.files])

def ensure_unique_page_ids(modules: list[Module]) -> list[Module]:
    """Disambiguate page IDs without making normal module URLs noisy."""
    by_id: dict[str, list[Module]] = {}
    for mod in modules:
        mod._page_id = None
        by_id.setdefault(mod.page_id, []).append(mod)
    for page_id, colliding in by_id.items():
        if len(colliding) > 1:
            for mod in colliding:
                suffix = hashlib.sha256(mod.name.encode()).hexdigest()[:8]
                mod._page_id = f"{page_id}-{suffix}"
    return modules

PACKAGE_MARKERS = {
    "package.json", "pyproject.toml", "Cargo.toml", "go.mod", "pom.xml",
    "build.gradle", "build.gradle.kts", "settings.gradle",
    "settings.gradle.kts", "build.sbt", "Gemfile",
    "composer.json", "mix.exs", "Package.swift",
}

def _patterns(value: object, field_name: str) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return value
    raise ValueError(f"module {field_name!r} must be a string or list of strings")

def root_is_package(root: Path, files: set[str]) -> bool:
    """Distinguish an actual root package from a workspace-only manifest."""
    if "package.json" in files:
        try:
            package = json.loads(_read_small(root, "package.json"))
            if package.get("name") and not package.get("workspaces"):
                return True
        except (json.JSONDecodeError, AttributeError):
            pass
    if "Cargo.toml" in files:
        text = _read_small(root, "Cargo.toml")
        if re.search(r"(?m)^\[package\]\s*$", text):
            return True
    if "pom.xml" in files:
        text = _read_small(root, "pom.xml")
        if "<artifactId>" in text and "<modules>" not in text:
            return True
    return any(marker in files for marker in (
        "pyproject.toml", "go.mod", "Gemfile", "composer.json", "mix.exs",
        "Package.swift", "build.gradle", "build.gradle.kts", "build.sbt"))

def discover_modules(root: Path, files: list[str], cfg: dict) -> list[Module]:
    """Apply explicit modules, package boundaries, then directory fallback."""
    remaining = set(files)
    modules: list[Module] = []
    claimed: dict[str, str] = {}
    specs = cfg.get("modules", [])
    if not isinstance(specs, list):
        raise ValueError("config 'modules' must be a list")

    for spec in specs:
        if not isinstance(spec, dict) or not isinstance(spec.get("name"), str):
            raise ValueError("each explicit module needs a string 'name'")
        name = spec["name"].strip()
        if not name:
            raise ValueError("explicit module names cannot be empty")
        includes = _patterns(spec.get("include", []), "include")
        if not includes:
            raise ValueError(f"explicit module {name!r} needs include patterns")
        excludes = _patterns(spec.get("exclude", []), "exclude")
        selected = sorted(
            f for f in files
            if any(fnmatch.fnmatch(f, pattern) for pattern in includes)
            and not any(fnmatch.fnmatch(f, pattern) for pattern in excludes))
        if not selected:
            raise ValueError(f"explicit module {name!r} matches no files")
        overlap = [f for f in selected if f in claimed]
        if overlap:
            other = claimed[overlap[0]]
            raise ValueError(
                f"explicit modules {other!r} and {name!r} overlap at {overlap[0]}")
        for f in selected:
            claimed[f] = name
        remaining.difference_update(selected)
        modules.append(Module(name, selected))

    # A package manifest below the repository root defines a semantic module.
    # Nested manifests win because files are assigned to the deepest boundary.
    boundaries = sorted({
        str(Path(f).parent).replace("\\", "/")
        for f in remaining
        if Path(f).name in PACKAGE_MARKERS and str(Path(f).parent) != "."
    }, key=lambda p: (-p.count("/"), p))
    boundary_files: dict[str, list[str]] = {boundary: [] for boundary in boundaries}
    for f in sorted(remaining):
        boundary = next(
            (b for b in boundaries if f == b or f.startswith(b + "/")), None)
        if boundary is not None:
            boundary_files[boundary].append(f)
    for boundary in sorted(boundary_files):
        selected = boundary_files[boundary]
        if not selected:
            continue
        remaining.difference_update(selected)
        if len(selected) <= cfg["max_module_files"]:
            modules.append(Module(boundary, selected))
        else:
            modules.extend(group_modules(selected, cfg["max_module_files"]))

    if remaining and root_is_package(root, remaining) \
            and len(remaining) <= cfg["max_module_files"]:
        modules.append(Module("(root)", sorted(remaining)))
        remaining.clear()
    modules.extend(group_modules(sorted(remaining), cfg["max_module_files"]))
    names: set[str] = set()
    for mod in modules:
        if mod.name in names:
            raise ValueError(
                f"module name {mod.name!r} is duplicated; adjust config patterns")
        names.add(mod.name)
    return ensure_unique_page_ids(modules)

def git_hash_of(root: Path, files: list[str]) -> str:
    """Stable content hash for a set of files (uses git blob hashes if available)."""
    h = hashlib.sha256()
    try:
        out = subprocess.run(["git", "ls-files", "-s", "--"] + files, cwd=root,
                             capture_output=True, text=True, check=True)
        h.update(out.stdout.encode())
        if out.stdout.strip():
            # include dirty working-tree changes
            diff = subprocess.run(["git", "diff", "--"] + files, cwd=root,
                                  capture_output=True, text=True)
            h.update(diff.stdout.encode())
            return h.hexdigest()[:16]
    except Exception:
        pass
    for f in files:
        p = root / f
        h.update(f.encode())
        try:
            h.update(hashlib.sha256(p.read_bytes()).digest())
        except OSError:
            pass
    return h.hexdigest()[:16]

SOURCE_EXTENSIONS = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".rs",
                     ".go", ".java", ".kt", ".rb", ".php", ".scala")
RELATIVE_IMPORT_RE = re.compile(
    r"(?:\bfrom\s+|\brequire\(\s*|\bimport\(\s*|@import\s+)"
    r"[\"'](\.{1,2}/[^\"']+)[\"']")
IMPORT_VALUE_RE = re.compile(
    r"(?:\bfrom\s+|\brequire\(\s*|\bimport\(\s*|@import\s+)"
    r"[\"']([^\"']+)[\"']")
SIDE_EFFECT_IMPORT_RE = re.compile(r"\bimport\s+[\"']([^\"']+)[\"']")
PYTHON_IMPORT_RE = re.compile(
    r"^\s*(?:from|import)\s+([A-Za-z_][A-Za-z0-9_.]*)", re.M)
PYTHON_RELATIVE_RE = re.compile(
    r"^\s*from\s+(\.+[A-Za-z0-9_.]*)\s+import\s+", re.M)
QUOTED_VALUE_RE = re.compile(r"[\"']([^\"'\n]+)[\"']")

def _read_small(root: Path, rel: str) -> str:
    try:
        path = root / rel
        if path.stat().st_size > 1_000_000:
            return ""
        return path.read_text(errors="replace")
    except OSError:
        return ""

def module_identities(root: Path, mod: Module) -> set[str]:
    """Extract importable package names from manifests owned by a module."""
    identities: set[str] = set()
    for rel in mod.files:
        name = Path(rel).name
        if name not in PACKAGE_MARKERS:
            continue
        text = _read_small(root, rel)
        if name in ("package.json", "composer.json"):
            try:
                value = json.loads(text).get("name")
                if isinstance(value, str):
                    identities.add(value)
            except (json.JSONDecodeError, AttributeError):
                pass
        elif name in ("pyproject.toml", "Cargo.toml"):
            sections = ("project", "tool.poetry") if name == "pyproject.toml" \
                else ("package",)
            for section in sections:
                match = re.search(
                    rf"(?ms)^\[{re.escape(section)}\]\s*(.*?)(?=^\[|\Z)", text)
                if match:
                    value = re.search(
                        r"(?m)^\s*name\s*=\s*[\"']([^\"']+)", match.group(1))
                    if value:
                        identities.add(value.group(1))
        elif name == "go.mod":
            match = re.search(r"(?m)^\s*module\s+(\S+)", text)
            if match:
                identities.add(match.group(1))
        elif name == "pom.xml":
            try:
                artifact = ET.fromstring(text).find("{*}artifactId")
                if artifact is not None and artifact.text:
                    identities.add(artifact.text.strip())
            except ET.ParseError:
                pass
        elif name == "build.sbt":
            identities.update(re.findall(
                r"(?m)^\s*(?:ThisBuild\s*/\s*)?name\s*:=\s*[\"']([^\"']+)", text))
        elif name == "mix.exs":
            identities.update(re.findall(r"\bapp:\s*:([a-zA-Z0-9_]+)", text))
        elif name in ("settings.gradle", "settings.gradle.kts"):
            identities.update(re.findall(
                r"\brootProject\.name\s*=\s*[\"']([^\"']+)", text))
    return {identity for identity in identities if len(identity) >= 2}

def _target_owner(source: str, spec: str,
                  file_owner: dict[str, str]) -> str | None:
    raw = spec.split("?", 1)[0].split("#", 1)[0]
    base = posixpath.normpath(posixpath.join(posixpath.dirname(source), raw))
    candidates = [base]
    stem, ext = posixpath.splitext(base)
    if ext:
        candidates.extend(stem + candidate_ext for candidate_ext in SOURCE_EXTENSIONS)
    else:
        candidates.extend(base + candidate_ext for candidate_ext in SOURCE_EXTENSIONS)
        candidates.extend(posixpath.join(base, "index" + candidate_ext)
                          for candidate_ext in SOURCE_EXTENSIONS)
        candidates.append(posixpath.join(base, "__init__.py"))
    return next((file_owner[c] for c in candidates if c in file_owner), None)

def _python_relative_owner(source: str, spec: str,
                           file_owner: dict[str, str]) -> str | None:
    dots = len(spec) - len(spec.lstrip("."))
    suffix = spec[dots:].replace(".", "/")
    base = posixpath.dirname(source)
    for _ in range(max(0, dots - 1)):
        base = posixpath.dirname(base)
    target = posixpath.join(base, suffix) if suffix else base
    candidates = [target + ".py", posixpath.join(target, "__init__.py")]
    return next((file_owner[c] for c in candidates if c in file_owner), None)

def _python_absolute_owner(spec: str,
                           file_owner: dict[str, str]) -> str | None:
    target = spec.replace(".", "/")
    candidates = [target + ".py", posixpath.join(target, "__init__.py")]
    return next((file_owner[c] for c in candidates if c in file_owner), None)

def module_dependency_graph(root: Path,
                            modules: list[Module]) -> dict[str, list[str]]:
    """Infer cross-module edges from relative imports and package identities."""
    file_owner = {f: mod.name for mod in modules for f in mod.files}
    identity_owners: dict[str, set[str]] = {}
    for mod in modules:
        for identity in module_identities(root, mod):
            identity_owners.setdefault(identity, set()).add(mod.name)
    identities = {identity: next(iter(owners))
                  for identity, owners in identity_owners.items()
                  if len(owners) == 1}
    graph: dict[str, set[str]] = {mod.name: set() for mod in modules}

    for mod in modules:
        for rel in mod.files:
            path = Path(rel)
            if path.suffix.lower() not in SOURCE_EXTENSIONS \
                    and path.name not in PACKAGE_MARKERS:
                continue
            text = _read_small(root, rel)
            if not text:
                continue
            for spec in RELATIVE_IMPORT_RE.findall(text):
                owner = _target_owner(rel, spec, file_owner)
                if owner and owner != mod.name:
                    graph[mod.name].add(owner)
            for spec in PYTHON_RELATIVE_RE.findall(text):
                owner = _python_relative_owner(rel, spec, file_owner)
                if owner and owner != mod.name:
                    graph[mod.name].add(owner)

            specs = set(IMPORT_VALUE_RE.findall(text))
            specs.update(SIDE_EFFECT_IMPORT_RE.findall(text))
            python_specs = set(PYTHON_IMPORT_RE.findall(text))
            specs.update(python_specs)
            if path.name in PACKAGE_MARKERS:
                specs.update(QUOTED_VALUE_RE.findall(text))
            for spec in python_specs:
                owner = _python_absolute_owner(spec, file_owner)
                if owner and owner != mod.name:
                    graph[mod.name].add(owner)
            for spec in specs:
                for identity, owner in identities.items():
                    if owner == mod.name:
                        continue
                    if spec == identity or spec.startswith(identity + "/") \
                            or spec.startswith(identity + "."):
                        graph[mod.name].add(owner)

            # Local path dependencies in Cargo/pyproject-style manifests.
            if Path(rel).name in PACKAGE_MARKERS:
                if Path(rel).name == "pom.xml":
                    try:
                        document = ET.fromstring(text)
                        artifacts = document.findall(
                            ".//{*}dependencies/{*}dependency/{*}artifactId")
                        for artifact in artifacts:
                            identity = (artifact.text or "").strip()
                            owner = identities.get(identity)
                            if owner and owner != mod.name:
                                graph[mod.name].add(owner)
                    except ET.ParseError:
                        pass
                for path_spec in re.findall(
                        r"\bpath\s*=\s*[\"']([^\"']+)[\"']", text):
                    target = posixpath.normpath(posixpath.join(
                        posixpath.dirname(rel), path_spec)).rstrip("/")
                    owner = next((candidate.name for candidate in modules
                                  if candidate.name != mod.name and any(
                                      f == target or f.startswith(target + "/")
                                      for f in candidate.files)), None)
                    if owner:
                        graph[mod.name].add(owner)
    return {name: sorted(dependencies) for name, dependencies in graph.items()}

def module_hash(root: Path, mod: Module, dependencies: list[str]) -> str:
    value = git_hash_of(root, mod.files) + "\0" + "\0".join(dependencies)
    return hashlib.sha256(value.encode()).hexdigest()[:16]

# --------------------------------------------------------------------------
# LLM backends
# --------------------------------------------------------------------------

def run_claude(prompt: str, cfg: dict, cwd: Path) -> str:
    cmd = ["claude", "-p", "--output-format", "text",
           "--model", cfg["model"]] + list(cfg.get("claude_args", []))
    proc = subprocess.run(cmd, input=prompt, cwd=cwd, capture_output=True,
                          text=True, timeout=cfg["timeout_seconds"])
    if proc.returncode != 0:
        raise RuntimeError(f"claude exited {proc.returncode}: {proc.stderr[:500]}")
    return proc.stdout.strip()

def run_api(prompt: str, cfg: dict) -> str:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY not set (required for backend=api)")
    model = cfg["model"]
    if model in ("sonnet", "opus", "haiku"):  # expand CLI-style aliases
        model = {"sonnet": "claude-sonnet-4-6", "opus": "claude-opus-4-8",
                 "haiku": "claude-haiku-4-5-20251001"}[model]
    body = json.dumps({"model": model, "max_tokens": 8000,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body,
        headers={"content-type": "application/json", "x-api-key": key,
                 "anthropic-version": "2023-06-01"})
    with urllib.request.urlopen(req, timeout=cfg["timeout_seconds"]) as r:
        data = json.loads(r.read())
    return "".join(b.get("text", "") for b in data.get("content", [])).strip()

def run_mock(prompt: str, cfg: dict) -> str:
    m = re.search(r"MODULE: (.+)", prompt)
    name = m.group(1) if m else "repository"
    if name.endswith(" (overview)"):
        repo = name.removesuffix(" (overview)")
        return (f"# {repo}\n\n<!--SUMMARY-->Mock repository overview for "
                f"{repo}, generated for deterministic pipeline testing."
                f"<!--/SUMMARY-->\n\n## What this repository is\n\nMock system.\n\n"
                f"## System architecture\n\n```mermaid\nflowchart LR\n"
                f"  A[Input] --> B[Output]\n```\n\n## Primary flow\n\n"
                f"```mermaid\nsequenceDiagram\n  A->>B: mock\n```\n\n"
                f"## Module index\n\n| Module | Description |\n|---|---|\n"
                f"| mock | Test module |\n\n## Infrastructure\n\n- Mock only\n\n"
                f"## Where to start reading\n\n1. Read the generated module page.\n")
    p = re.search(r"^FILES IN THIS MODULE:\n- ([^\n]+)", prompt, re.M)
    path = p.group(1) if p else "README.md"
    return (f"# {name}\n\n<!--SUMMARY-->Mock summary for {name}: pipeline "
            f"test output.<!--/SUMMARY-->\n\n## Architecture\n\n```mermaid\n"
            f"flowchart LR\n  A[Module] --> B[Output]\n```\n\n## Key flows\n\n"
            f"`{path}`\n\n```text\nmock flow\n```\n\n## Key components\n\n"
            f"| File or Symbol | Role |\n|---|---|\n| `{path}` | Mock input |\n\n"
            f"`{path}`\n\n```text\nmock component\n```\n\n"
            f"## Infrastructure & dependencies\n\nNone in mock mode.\n\n"
            f"## Gotchas & invariants\n\nMock output only.\n")

def call_llm(prompt: str, cfg: dict, cwd: Path) -> str:
    b = cfg["backend"]
    if b in ("claude", "claude-context"):
        return run_claude(prompt, cfg, cwd)
    if b == "api":
        return run_api(prompt, cfg)
    if b == "mock":
        return run_mock(prompt, cfg)
    raise RuntimeError(f"unknown backend {b!r}")

# --------------------------------------------------------------------------
# Prompts
# --------------------------------------------------------------------------

MODULE_PROMPT_AGENT = """\
You are generating one page of an internal code wiki for this repository.
Work ONLY from the actual code. Use your Read/Glob/Grep tools to explore the
module before writing anything. Do not guess; if something is unclear, say so.

MODULE: {name}
FILES IN THIS MODULE:
{filelist}

HEURISTIC CROSS-MODULE DEPENDENCIES (verify against the code):
{dependency_hints}

Write a single Markdown wiki page with EXACTLY this shape:

# {name}

<!--SUMMARY-->One dense paragraph (3-5 sentences): what this module is, what
it's responsible for, the key infrastructure it touches, and how it relates
to the rest of the repo.<!--/SUMMARY-->

## Architecture
Lead with one ```mermaid``` block (flowchart or classDiagram) showing the
module's internal structure and its place in the wider system, followed by
at most 2-3 sentences of orientation. Keep node labels short; do not use
parentheses or special characters inside node labels.
## Key flows
The 1-3 most important logic paths through this module (request handling,
data transformation, lifecycle, core algorithm). For each: a ```mermaid```
sequenceDiagram or flowchart of the steps, and/or a short verbatim code
excerpt (5-15 lines, fenced with the language) of the core logic, prefixed
by its repo-relative path in backticks, e.g. `{example}`. At most 2
sentences of prose per flow.
## Key components
A markdown table: File or Symbol | Role. One row per important file, class,
or function, referenced by repo-relative path in backticks. After the table,
one verbatim excerpt of the single most load-bearing function or type
(signature plus the lines that matter).
## Infrastructure & dependencies
Entry points, config files, env vars, external services, storage, build/run
commands, and inbound/outbound dependencies on other parts of the repo
(imports, calls, shared types). Name concrete symbols and paths.
## Gotchas & invariants
Non-obvious behavior, ordering constraints, error handling, TODO/FIXME debt.

Rules: output ONLY the markdown page, no preamble. Show, don't tell: every
section should center on a diagram, code excerpt, or table, with prose only
to connect them. Copy excerpts verbatim from the actual files and prefix
each with its repo-relative path in backticks so the wiki can link it. Be
specific and concrete — named functions, types, routes, tables. Keep prose
under ~400 words total; diagrams, code blocks, and tables do not count.
"""

MODULE_PROMPT_CONTEXT = MODULE_PROMPT_AGENT.replace(
    "Use your Read/Glob/Grep tools to explore the\nmodule before writing anything.",
    "The relevant file contents are inlined below.") + """
FILE CONTENTS (possibly truncated):
{contents}
"""

OVERVIEW_PROMPT = """\
You are writing the front page of an internal code wiki for the repository
"{repo}". Below are the generated summaries of every module. Synthesize them.

MODULE: {repo} (overview)

MODULE SUMMARIES:
{summaries}

Write a single Markdown page with EXACTLY this shape:

# {repo}

<!--SUMMARY-->One paragraph: what this system is and does.<!--/SUMMARY-->

## What this repository is
2-4 sentences: the system, its domain, and its users.
## System architecture
One ```mermaid``` flowchart of the major modules and the direction of
dependencies/data flow between them; use subgraphs to group layers (entry
points, core logic, infrastructure). Short labels, no parentheses in labels.
Follow with at most 4 sentences on how the layers fit together.
## Primary flow
One ```mermaid``` sequenceDiagram (or flowchart) tracing the single most
important end-to-end path through the system — from entry point to output —
naming the modules it crosses. At most 2 sentences of commentary.
## Module index
A markdown table: Module | One-line description. One row per module, using
the exact module names given above.
## Infrastructure
A compact list: entry points, configuration, storage/state, external
services, and how the system is built and run. Include only what the module
summaries support; omit items the summaries don't mention.
## Where to start reading
For a new engineer: the 3-5 files or modules to read first, and in what order.

Rules: output ONLY the markdown, no preamble. Prefer diagrams and tables
over prose; keep prose under ~300 words total (diagrams and tables do not
count). Do not invent details the summaries don't support.
"""

CHAT_PROMPT = """\
You are the Q&A agent for the internal code wiki of repository "{repo}".
Answer the question using the wiki pages below as your primary source. When
you reference code, cite repo-relative file paths in backticks. If the wiki
doesn't contain the answer, say what is missing rather than guessing.

QUESTION: {question}

WIKI PAGES:
{pages}
"""

# --------------------------------------------------------------------------
# Generation
# --------------------------------------------------------------------------

def dependency_hints(dependencies: list[str]) -> str:
    return ("\n".join(f"- {name}" for name in dependencies)
            if dependencies else "- none detected")

def build_module_prompt(root: Path, mod: Module, cfg: dict,
                        dependencies: list[str]) -> str:
    filelist = "\n".join(f"- {f}" for f in mod.files[:400])
    example = mod.files[0] if mod.files else "src/main.rs"
    if cfg["backend"] in ("claude",):
        return MODULE_PROMPT_AGENT.format(name=mod.name, filelist=filelist,
                                          example=example,
                                          dependency_hints=dependency_hints(
                                              dependencies))
    # inline contents for context-style backends
    budget = cfg["max_context_bytes"]
    per_file = max(2000, budget // max(1, len(mod.files)))
    chunks, used = [], 0
    for f in mod.files:
        if not looks_texty(f):
            continue
        try:
            text = (root / f).read_text(errors="replace")
        except OSError:
            continue
        snippet = text[:per_file]
        block = f"\n===== {f} =====\n{snippet}\n"
        if used + len(block) > budget:
            break
        chunks.append(block)
        used += len(block)
    return MODULE_PROMPT_CONTEXT.format(name=mod.name, filelist=filelist,
                                        example=example,
                                        dependency_hints=dependency_hints(
                                            dependencies),
                                        contents="".join(chunks))

def extract_summary(md: str) -> str:
    m = re.search(r"<!--SUMMARY-->(.*?)<!--/SUMMARY-->", md, re.S)
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip()
    for line in md.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return line[:300]
    return ""

MODULE_HEADINGS = (
    "## Architecture",
    "## Key flows",
    "## Key components",
    "## Infrastructure & dependencies",
    "## Gotchas & invariants",
)

OVERVIEW_HEADINGS = (
    "## What this repository is",
    "## System architecture",
    "## Primary flow",
    "## Module index",
    "## Infrastructure",
    "## Where to start reading",
)

def validate_page(md: str, *, module: Module | None = None,
                  overview: bool = False,
                  known_files: set[str] | None = None) -> None:
    """Reject incomplete model output before it can be marked fresh."""
    kind = "overview" if overview else f"module {module.name!r}"
    if not md.lstrip().startswith("# "):
        raise ValueError(f"{kind} page must start with a level-one heading")
    summary = extract_summary(md)
    if len(summary) < 20 or "<!--SUMMARY-->" not in md or "<!--/SUMMARY-->" not in md:
        raise ValueError(f"{kind} page is missing a substantive SUMMARY block")
    required = OVERVIEW_HEADINGS if overview else MODULE_HEADINGS
    missing = [heading for heading in required if heading not in md]
    if missing:
        raise ValueError(f"{kind} page is missing headings: {', '.join(missing)}")
    if not re.search(r"```mermaid\s*\n", md):
        raise ValueError(f"{kind} page must contain a Mermaid diagram")
    if module is not None:
        cited = set(re.findall(r"`([^`\n]+)`", md))
        if not cited.intersection(module.files):
            raise ValueError(
                f"module {module.name!r} page must cite at least one module file")
        if known_files is not None:
            pathlike = {ref for ref in cited
                        if "/" in ref and bool(Path(ref).suffix)}
            unknown = sorted(pathlike - known_files)
            if unknown:
                raise ValueError("page cites unknown repository paths: "
                                 + ", ".join(unknown[:5]))

def generate(root: Path, cfg: dict, full: bool, quiet: bool) -> None:
    t0 = time.time()
    files = list_files(root, cfg)
    modules = discover_modules(root, files, cfg)
    graph = module_dependency_graph(root, modules)
    state = load_state(root)
    wiki = root / WIKI_DIR / "wiki"
    wiki.mkdir(parents=True, exist_ok=True)

    stale: list[tuple[Module, str]] = []
    fresh_names = set()
    for mod in modules:
        h = module_hash(root, mod, graph[mod.name])
        prev = state["modules"].get(mod.name, {})
        if full or prev.get("hash") != h or not (wiki / f"{mod.page_id}.md").exists():
            stale.append((mod, h))
        else:
            fresh_names.add(mod.name)

    # prune modules that no longer exist
    current = {m.name for m in modules}
    for gone in [n for n in state["modules"] if n not in current]:
        pid = state["modules"][gone].get("page_id")
        if pid:
            (wiki / f"{pid}.md").unlink(missing_ok=True)
        del state["modules"][gone]

    if not quiet:
        print(f"{len(modules)} modules, {len(stale)} stale, "
              f"{len(fresh_names)} up to date")

    errors: list[str] = []

    def work(item: tuple[Module, str]) -> None:
        mod, h = item
        try:
            prompt = build_module_prompt(root, mod, cfg, graph[mod.name])
            md = call_llm(prompt, cfg, root)
            if not md.strip().startswith("#"):
                md = f"# {mod.name}\n\n{md}"
            validate_page(md, module=mod, known_files=set(files))
            (wiki / f"{mod.page_id}.md").write_text(md)
            state["modules"][mod.name] = {
                "hash": h, "page_id": mod.page_id,
                "summary": extract_summary(md),
                "files": mod.files, "dependencies": graph[mod.name],
                "generated_at": int(time.time()),
            }
            if not quiet:
                print(f"  ✓ {mod.name}")
        except Exception as e:
            errors.append(f"{mod.name}: {e}")
            if not quiet:
                print(f"  ✗ {mod.name}: {e}", file=sys.stderr)

    if stale:
        with cf.ThreadPoolExecutor(max_workers=cfg["workers"]) as ex:
            list(ex.map(work, stale))

    for mod in modules:
        if mod.name in state["modules"]:
            state["modules"][mod.name]["dependencies"] = graph[mod.name]

    # Overview page: regenerate whenever anything changed (or missing).
    overview_path = wiki / "overview.md"
    need_overview = bool(stale or full or not overview_path.exists())
    if need_overview and not errors:
        summaries = "\n".join(
            f"- **{name}** (depends on: "
            f"{', '.join(graph.get(name, [])) or 'none detected'}): "
            f"{info.get('summary','(no summary)')}"
            for name, info in sorted(state["modules"].items()))
        try:
            md = call_llm(OVERVIEW_PROMPT.format(repo=root.name,
                                                 summaries=summaries), cfg, root)
            validate_page(md, overview=True)
            overview_path.write_text(md)
            if not quiet:
                print("  ✓ overview")
        except Exception as e:
            errors.append(f"overview: {e}")
            if not quiet:
                print(f"  ✗ overview: {e}", file=sys.stderr)
    elif need_overview and errors and not quiet:
        print("  - overview skipped because one or more module pages failed",
              file=sys.stderr)

    save_state(root, state)
    write_manifest(root, state, files)
    write_viewer(root)
    if not quiet:
        print(f"done in {time.time()-t0:.1f}s → {wiki/'index.html'}")
        if errors:
            print(f"{len(errors)} module(s) failed; rerun `repowiki generate` "
                  f"to retry just those.", file=sys.stderr)

def write_manifest(root: Path, state: dict, files: list[str]) -> None:
    pages = [{"id": "overview", "title": f"{root.name} — overview",
              "summary": "", "module": "(overview)"}]
    for name, info in sorted(state["modules"].items()):
        pages.append({"id": info["page_id"], "title": name,
                      "summary": info.get("summary", ""),
                      "generated_at": info.get("generated_at", 0),
                      "dependencies": info.get("dependencies", []),
                      "module": name})
    manifest = {"repo": root.name, "generated": int(time.time()),
                "pages": pages, "files": files}
    (root / WIKI_DIR / "wiki" / "manifest.json").write_text(
        json.dumps(manifest, indent=1))

def status(root: Path, cfg: dict) -> None:
    files = list_files(root, cfg)
    modules = discover_modules(root, files, cfg)
    graph = module_dependency_graph(root, modules)
    state = load_state(root)
    for mod in modules:
        h = module_hash(root, mod, graph[mod.name])
        prev = state["modules"].get(mod.name, {})
        mark = "fresh" if prev.get("hash") == h else "STALE"
        print(f"  [{mark}] {mod.name}  ({len(mod.files)} files)")
    for name, _ in removed_modules(state, modules):
        print(f"  [REMOVED] {name}")

# --------------------------------------------------------------------------
# Plumbing for in-session agents (Claude Code plugin mode)
#
# `plan` emits the stale modules plus ready-to-use page prompts as JSON;
# an in-session agent (which already has Read/Glob/Grep) writes each page
# itself and hands it back via `commit-page` / `commit-overview`, which do
# the deterministic bookkeeping: hashing, state, manifest, viewer.
# --------------------------------------------------------------------------

def current_modules(root: Path, cfg: dict) -> list[Module]:
    files = list_files(root, cfg)
    return discover_modules(root, files, cfg)

def module_snapshot_hash(root: Path, modules: list[Module],
                         graph: dict[str, list[str]] | None = None) -> str:
    graph = graph or module_dependency_graph(root, modules)
    snapshot = "\n".join(
        f"{mod.name}\0{module_hash(root, mod, graph[mod.name])}"
        for mod in modules)
    return hashlib.sha256(snapshot.encode()).hexdigest()[:16]

def removed_modules(state: dict, modules: list[Module]) -> list[tuple[str, str]]:
    current = {m.name for m in modules}
    return [(name, info.get("page_id", ""))
            for name, info in state["modules"].items()
            if name not in current]

def prune_removed(root: Path, state: dict, modules: list[Module]) -> list[str]:
    wiki = root / WIKI_DIR / "wiki"
    removed = removed_modules(state, modules)
    for name, page_id in removed:
        if page_id:
            (wiki / f"{page_id}.md").unlink(missing_ok=True)
        del state["modules"][name]
    return [name for name, _ in removed]

def plan_cmd(root: Path, cfg: dict, full: bool) -> None:
    state = load_state(root)
    wiki = root / WIKI_DIR / "wiki"
    modules = current_modules(root, cfg)
    graph = module_dependency_graph(root, modules)
    removed = removed_modules(state, modules)
    out = {"repo": root.name, "wiki_dir": str(wiki), "stale": [],
           "fresh": [], "removed": [name for name, _ in removed],
           "dependencies": graph,
           "overview_hash": module_snapshot_hash(root, modules, graph)}
    for mod in modules:
        h = module_hash(root, mod, graph[mod.name])
        prev = state["modules"].get(mod.name, {})
        if full or prev.get("hash") != h \
                or not (wiki / f"{mod.page_id}.md").exists():
            filelist = "\n".join(f"- {f}" for f in mod.files[:400])
            out["stale"].append({
                "module": mod.name, "page_id": mod.page_id,
                "files": mod.files, "hash": h,
                "dependencies": graph[mod.name],
                "prompt": MODULE_PROMPT_AGENT.format(
                    name=mod.name, filelist=filelist,
                    example=mod.files[0] if mod.files else "src/main.rs",
                    dependency_hints=dependency_hints(graph[mod.name])),
            })
        else:
            out["fresh"].append(mod.name)
    out["overview_stale"] = bool(
        out["stale"] or removed or not (wiki / "overview.md").exists())
    print(json.dumps(out, indent=1))

def read_page_input(args) -> str:
    md = Path(args.file).read_text() if args.file else sys.stdin.read()
    if not md.strip():
        sys.exit("empty page content")
    return md

def commit_page(root: Path, cfg: dict, module: str, md: str,
                expected_hash: str | None = None) -> None:
    modules = current_modules(root, cfg)
    graph = module_dependency_graph(root, modules)
    match = next((m for m in modules if m.name == module), None)
    if match is None:
        sys.exit(f"unknown module {module!r} — run `repowiki plan` for the "
                 f"current module list")
    if not md.strip().startswith("#"):
        md = f"# {module}\n\n{md}"
    current_hash = module_hash(root, match, graph[match.name])
    if expected_hash is not None and current_hash != expected_hash:
        sys.exit(f"module {module!r} changed after planning — run `repowiki "
                 f"plan` again (expected {expected_hash}, found {current_hash})")
    try:
        validate_page(md, module=match,
                      known_files=set(list_files(root, cfg)))
    except ValueError as e:
        sys.exit(f"invalid page: {e}")
    state = load_state(root)
    wiki = root / WIKI_DIR / "wiki"
    wiki.mkdir(parents=True, exist_ok=True)
    (wiki / f"{match.page_id}.md").write_text(md)
    state["modules"][module] = {
        "hash": current_hash, "page_id": match.page_id,
        "summary": extract_summary(md), "files": match.files,
        "dependencies": graph[match.name],
        "generated_at": int(time.time()),
    }
    prune_removed(root, state, modules)
    for current in modules:
        if current.name in state["modules"]:
            state["modules"][current.name]["dependencies"] = graph[current.name]
    save_state(root, state)
    write_manifest(root, state, list_files(root, cfg))
    write_viewer(root)
    print(f"committed {match.page_id}.md")

def overview_prompt(root: Path) -> None:
    cfg = load_config(root)
    state = load_state(root)
    modules = current_modules(root, cfg)
    graph = module_dependency_graph(root, modules)
    current = {m.name for m in modules}
    active = {name: info for name, info in state["modules"].items()
              if name in current}
    if not active:
        sys.exit("no module pages yet — commit module pages first")
    stale = [m.name for m in modules
             if active.get(m.name, {}).get("hash")
             != module_hash(root, m, graph[m.name])]
    if stale:
        sys.exit("module pages are stale or missing — commit them first: "
                 + ", ".join(stale))
    summaries = "\n".join(
        f"- **{name}** (depends on: "
        f"{', '.join(graph.get(name, [])) or 'none detected'}): "
        f"{info.get('summary', '(no summary)')}"
        for name, info in sorted(active.items()))
    print(OVERVIEW_PROMPT.format(repo=root.name, summaries=summaries))

def commit_overview(root: Path, cfg: dict, md: str,
                    expected_hash: str | None = None) -> None:
    state = load_state(root)
    modules = current_modules(root, cfg)
    graph = module_dependency_graph(root, modules)
    current_hash = module_snapshot_hash(root, modules, graph)
    if expected_hash is not None and current_hash != expected_hash:
        sys.exit("repository changed after planning the overview — re-plan "
                 f"(expected {expected_hash}, found {current_hash})")
    try:
        validate_page(md, overview=True)
    except ValueError as e:
        sys.exit(f"invalid overview: {e}")
    wiki = root / WIKI_DIR / "wiki"
    wiki.mkdir(parents=True, exist_ok=True)
    prune_removed(root, state, modules)
    for current in modules:
        if current.name in state["modules"]:
            state["modules"][current.name]["dependencies"] = graph[current.name]
    (wiki / "overview.md").write_text(md)
    save_state(root, state)
    write_manifest(root, state, list_files(root, cfg))
    write_viewer(root)
    print("committed overview.md")

# --------------------------------------------------------------------------
# Chat
# --------------------------------------------------------------------------

def chat(root: Path, cfg: dict, question: str) -> None:
    wiki = root / WIKI_DIR / "wiki"
    state = load_state(root)
    if not (wiki / "overview.md").exists() and not state["modules"]:
        sys.exit("no wiki yet — run `repowiki generate` first")
    qterms = set(re.findall(r"[a-zA-Z_][a-zA-Z0-9_]+", question.lower()))

    def score(name: str, info: dict) -> int:
        hay = (name + " " + info.get("summary", "") +
               " " + " ".join(info.get("files", [])) +
               " " + " ".join(info.get("dependencies", []))).lower()
        return sum(1 for t in qterms if t in hay)

    ranked = sorted(state["modules"].items(), key=lambda kv: -score(*kv))
    chosen = ["overview"] + [info["page_id"] for _, info in ranked[:3]]
    pages = []
    for pid in chosen:
        p = wiki / f"{pid}.md"
        if p.exists():
            pages.append(f"\n===== PAGE {pid} =====\n{p.read_text()[:20000]}")
    prompt = CHAT_PROMPT.format(repo=root.name, question=question,
                                pages="".join(pages))
    print(call_llm(prompt, cfg, root))

# --------------------------------------------------------------------------
# Serve (wiki + read-only source browser)
# --------------------------------------------------------------------------

VIEWER_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline' "
              "https://cdnjs.cloudflare.com; style-src 'self' 'unsafe-inline'; "
              "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
              "base-uri 'none'; frame-ancestors 'none'")

def safe_source_target(root: Path, rel: str,
                       allowed_files: set[str]) -> Path | None:
    """Resolve a manifest file without allowing absolute or sibling paths."""
    rel = urllib.parse.unquote(rel)
    candidate = Path(rel)
    if candidate.is_absolute() or rel not in allowed_files:
        return None
    root_resolved = root.resolve()
    target = (root_resolved / candidate).resolve()
    if not target.is_relative_to(root_resolved) or not target.is_file():
        return None
    return target

def serve(root: Path, port: int) -> None:
    wiki = root / WIKI_DIR / "wiki"
    if not (wiki / "index.html").exists():
        sys.exit("no wiki yet — run `repowiki generate` first")

    allowed_files = set(list_files(root, load_config(root)))

    class Handler(http.server.SimpleHTTPRequestHandler):
        def end_headers(self):
            self.send_header("Content-Security-Policy", VIEWER_CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            super().end_headers()

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            if path.startswith("/src/"):
                rel = path[len("/src/"):]
                target = safe_source_target(root, rel, allowed_files)
                if target is None:
                    self.send_error(404); return
                body = source_page(urllib.parse.unquote(rel), target)
                data = body.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            return super().do_GET()

        def log_message(self, *a): pass

    os.chdir(wiki)
    with http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler) as srv:
        print(f"wiki:   http://127.0.0.1:{port}/")
        print("source: /src/<path> (read-only) — Ctrl+C to stop")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass

def source_page(rel: str, target: Path) -> str:
    try:
        text = target.read_text(errors="replace")
    except OSError:
        text = "(binary or unreadable file)"
    lines = "".join(
        f'<span class="ln" id="L{i}">{i:>5}</span>{html.escape(l)}\n'
        for i, l in enumerate(text.splitlines(), 1))
    return f"""<!doctype html><meta charset=utf-8>
<title>{html.escape(rel)}</title>
<style>
 body{{margin:0;background:#14161a;color:#d6d3cb;font:13px/1.5 ui-monospace,
  SFMono-Regular,Menlo,Consolas,monospace}}
 header{{position:sticky;top:0;background:#1b1e24;border-bottom:1px solid #2a2e36;
  padding:10px 16px;color:#e8b153;font-weight:600}}
 pre{{margin:0;padding:12px 0;white-space:pre;overflow-x:auto}}
 .ln{{display:inline-block;width:56px;color:#565c68;user-select:none;
  padding-right:14px;text-align:right}}
</style>
<header>{html.escape(rel)}</header><pre>{lines}</pre>"""

# --------------------------------------------------------------------------
# Git hook
# --------------------------------------------------------------------------

def install_hook(root: Path, assume_yes: bool = False) -> None:
    hooks = root / ".git" / "hooks"
    if not hooks.is_dir():
        sys.exit("not a git repo (no .git/hooks)")
    warning = ("The post-commit hook starts wiki generation after every commit. "
               "It may consume model quota and sends repository context through "
               "the configured backend.")
    if not assume_yes:
        print(f"warning: {warning}", file=sys.stderr)
        if not sys.stdin.isatty():
            sys.exit("rerun with `repowiki hook --yes` after confirming")
        if input("Install the hook? [y/N] ").strip().lower() not in ("y", "yes"):
            sys.exit("hook not installed")
    script = hooks / "post-commit"
    lock = shlex.quote(str(root / ".git" / "repowiki-generate.lock"))
    python = shlex.quote(sys.executable)
    executable = shlex.quote(str(Path(__file__).resolve()))
    line = (f'( lock={lock}; mkdir "$lock" 2>/dev/null || exit 0; '
            f'trap \'rmdir "$lock"\' EXIT; {python} {executable} generate '
            f'--quiet ) >/dev/null 2>&1 &\n')
    if script.exists() and "repowiki" not in script.read_text():
        script.write_text(script.read_text().rstrip() + "\n# repowiki\n" + line)
    else:
        script.write_text("#!/bin/sh\n# repowiki\n" + line)
    script.chmod(0o755)
    print(f"installed {script} — wiki regenerates in the background after each commit")

# --------------------------------------------------------------------------
# Viewer (single-page app written into the wiki dir)
# --------------------------------------------------------------------------

def write_viewer(root: Path) -> None:
    (root / WIKI_DIR / "wiki" / "index.html").write_text(VIEWER_HTML)

VIEWER_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'self'; script-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'">
<title>repowiki</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/marked/12.0.0/marked.min.js" integrity="sha512-tjg8I2d6Fi0OBGz1csmr7RfI4uupYaCfL/RqhVRTS42RMGwfBsjwBGmhzhI+e2dPmyew8cFkoxnVkGvADDLvbg==" crossorigin="anonymous"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/mermaid/10.9.0/mermaid.min.js" integrity="sha512-gx05X612uoaolzJ5Ee/786b3th+qzAm90TOvRwZJwnE8yr0sHQG8eLxdR0/Hbqc2IFh2mWHzzXk79g3atNSwsQ==" crossorigin="anonymous"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/dompurify/3.4.11/purify.min.js" integrity="sha512-vBe+8DnrK9HGgW5O2AOqY/sJxCkEXEilaOolPs6lx/dxgn9K7dJIsHCOYAJL9ZaqImJbeV9MQsLLaSToUWSCXQ==" crossorigin="anonymous"></script>
<script id="bundle" type="application/json">null</script>
<style>
:root{
  --bg:#14161a; --panel:#1b1e24; --line:#2a2e36; --ink:#d6d3cb;
  --dim:#8b8f98; --amber:#e8b153; --amber-dim:#a97e2f; --code:#22262e;
  --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;
  --sans:-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.65 var(--sans);
  display:grid;grid-template-columns:290px 1fr;min-height:100vh}
aside{background:var(--panel);border-right:1px solid var(--line);
  padding:0;position:sticky;top:0;height:100vh;overflow-y:auto}
.brand{padding:18px 18px 12px;border-bottom:1px solid var(--line)}
.brand h1{margin:0;font:600 15px var(--mono);letter-spacing:.06em;
  color:var(--amber)}
.brand .repo{color:var(--dim);font:12px var(--mono);margin-top:4px;
  word-break:break-all}
.brand .stamp{color:var(--dim);font:11px var(--mono);margin-top:2px}
.search{padding:12px 14px;border-bottom:1px solid var(--line)}
.search input{width:100%;background:var(--bg);border:1px solid var(--line);
  color:var(--ink);border-radius:6px;padding:7px 10px;font:13px var(--mono)}
.search input:focus{outline:none;border-color:var(--amber-dim)}
nav{padding:10px 8px 30px}
nav a{display:block;padding:6px 10px;border-radius:6px;color:var(--ink);
  text-decoration:none;font:13px var(--mono);white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis}
nav a:hover{background:var(--code)}
nav a.active{background:var(--code);color:var(--amber)}
nav a .depth1{opacity:.9}
main{padding:42px 56px 120px;max-width:960px;width:100%}
main h1{font:600 30px/1.25 var(--sans);letter-spacing:-.01em;margin:0 0 6px;
  border-bottom:1px solid var(--line);padding-bottom:14px}
main h2{font-size:20px;margin-top:36px;color:var(--amber)}
main h3{font-size:16px;margin-top:26px}
main a{color:var(--amber);text-decoration:none;border-bottom:1px solid
  var(--amber-dim)}
main a:hover{border-bottom-color:var(--amber)}
code{background:var(--code);border:1px solid var(--line);border-radius:4px;
  padding:1px 5px;font:12.5px var(--mono)}
pre{background:var(--code);border:1px solid var(--line);border-radius:8px;
  padding:14px;overflow-x:auto}
pre code{background:none;border:none;padding:0}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{border:1px solid var(--line);padding:7px 10px;text-align:left}
th{background:var(--code);color:var(--amber)}
.mermaid{background:var(--panel);border:1px solid var(--line);
  border-radius:8px;padding:16px;margin:16px 0;text-align:center}
.results{padding:8px 14px}
.results .hit{padding:8px 10px;border-bottom:1px solid var(--line);
  cursor:pointer;font-size:13px}
.results .hit:hover{background:var(--code)}
.results .hit .t{color:var(--amber);font-family:var(--mono)}
.results .hit .s{color:var(--dim);font-size:12px}
.empty{color:var(--dim);padding:40px;text-align:center;font:14px var(--mono)}
@media (max-width:860px){body{grid-template-columns:1fr}
  aside{position:static;height:auto}}
</style></head><body>
<aside>
  <div class="brand"><h1>repowiki</h1>
    <div class="repo" id="repoName"></div>
    <div class="stamp" id="stamp"></div></div>
  <div class="search"><input id="q" placeholder="search pages… ( / )"
    autocomplete="off"></div>
  <div class="results" id="results" hidden></div>
  <nav id="nav"></nav>
</aside>
<main id="content"><div class="empty">loading…</div></main>
<script>
mermaid.initialize({startOnLoad:false, securityLevel:"strict", theme:"dark",
  themeVariables:{background:"#1b1e24", primaryColor:"#22262e",
    primaryTextColor:"#d6d3cb", primaryBorderColor:"#2a2e36",
    lineColor:"#8b8f98", secondaryColor:"#22262e", tertiaryColor:"#1b1e24"}});

let M=null, fileSet=new Set(), searchIndex=null;

// Non-null only in a standalone export: {manifest, pages:{id:markdown}}.
// When present the viewer never touches the network or the filesystem, so the
// single .html works from file:// with no server.
const BUNDLE = JSON.parse(document.getElementById("bundle").textContent);

async function loadPage(id){
  if(BUNDLE){
    const md = BUNDLE.pages[id];
    if(md == null) throw new Error("no such page");
    return md;
  }
  return (await fetch(id+".md")).text();
}

async function boot(){
  M = BUNDLE ? BUNDLE.manifest : await (await fetch("manifest.json")).json();
  fileSet = new Set(M.files);
  document.getElementById("repoName").textContent = M.repo;
  document.getElementById("stamp").textContent =
    "generated " + new Date(M.generated*1000).toLocaleString();
  const nav = document.getElementById("nav");
  nav.innerHTML = M.pages.map(p=>{
    const depth = (p.module.match(/\//g)||[]).length;
    const label = p.id==="overview" ? "⌂ overview"
      : "  ".repeat(Math.min(depth,2)) + p.module;
    return `<a href="#${p.id}" data-id="${p.id}"
      title="${esc(p.summary||p.module)}">${esc(label)}</a>`;
  }).join("");
  window.addEventListener("hashchange", route);
  route();
}
function esc(s){return (s||"").replace(/[&<>"]/g,
  c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]))}

async function route(){
  const id = location.hash.slice(1) || "overview";
  document.querySelectorAll("nav a").forEach(a=>
    a.classList.toggle("active", a.dataset.id===id));
  const el = document.getElementById("content");
  try{
    const md = await loadPage(id);
    const rendered=marked.parse(md.replace(/<!--SUMMARY-->|<!--\/SUMMARY-->/g,""));
    el.innerHTML=DOMPurify.sanitize(rendered, {
      USE_PROFILES:{html:true}, FORBID_TAGS:["style","form"]});
    linkifyPaths(el);
    renderMermaid(el);
    crossLink(el);
    el.scrollIntoView();
  }catch(e){ el.innerHTML = '<div class="empty">page not found</div>'; }
}

// turn `path/to/file.rs` code spans that match real repo files into /src/ links.
// fileSet is empty in a standalone export — no source browser to link to.
function linkifyPaths(el){
  if(!fileSet.size) return;
  el.querySelectorAll("code").forEach(c=>{
    if(c.parentElement.tagName==="PRE") return;
    const t=c.textContent.trim();
    if(fileSet.has(t)){
      const a=document.createElement("a");
      a.href="/src/"+encodeURIComponent(t); a.target="_blank";
      a.rel="noopener"; a.appendChild(c.cloneNode(true));
      c.replaceWith(a);
    }
  });
}
// module names inside tables/lists become wiki links
function crossLink(el){
  const byName={}; M.pages.forEach(p=>byName[p.module]=p.id);
  el.querySelectorAll("td,li,p").forEach(n=>{
    if(n.querySelector("a,code,pre")) return;
    const t=n.textContent.trim();
    if(byName[t]){ n.innerHTML=`<a href="#${byName[t]}">${esc(t)}</a>`; }
  });
}
async function renderMermaid(el){
  const blocks=[...el.querySelectorAll("pre code.language-mermaid, pre code.lang-mermaid")];
  for(const [i,c] of blocks.entries()){
    const div=document.createElement("div");
    div.className="mermaid"; div.id="mmd"+i;
    const src=c.textContent;
    c.closest("pre").replaceWith(div);
    try{ const {svg}=await mermaid.render("g"+i+Date.now(), src);
      div.innerHTML=DOMPurify.sanitize(svg, {USE_PROFILES:{svg:true,svgFilters:true}}); }
    catch(e){ div.innerHTML="<pre>"+esc(src)+"</pre>"; }
  }
}

// search
const q=document.getElementById("q"), res=document.getElementById("results");
let searchGeneration=0;
async function getSearchIndex(){
  if(!searchIndex){
    searchIndex=Promise.all(M.pages.map(async p=>{
      let md=""; try{md=await loadPage(p.id)}catch(e){}
      const plain=md.replace(/```[a-zA-Z0-9_-]*\n/g," ").replace(/```/g," ")
        .replace(/[#*`|<>\[\]()]/g," ")
        .replace(/\s+/g," ").trim();
      return {page:p, plain, hay:(p.module+" "+(p.summary||"")+" "+
        (p.dependencies||[]).join(" ")+" "+plain).toLowerCase()};
    }));
  }
  return searchIndex;
}
q.addEventListener("input", async ()=>{
  const generation=++searchGeneration;
  const term=q.value.trim().toLowerCase();
  if(!term){res.hidden=true;res.innerHTML="";return}
  res.hidden=false;
  res.innerHTML='<div class="hit"><div class="s">searching…</div></div>';
  const entries=await getSearchIndex();
  if(generation!==searchGeneration) return;
  const hits=entries.filter(e=>e.hay.includes(term)).slice(0,12);
  res.hidden=false;
  res.innerHTML=hits.map(e=>`<div class="hit" data-id="${e.page.id}">
    <div class="t">${esc(e.page.module)}</div>
    <div class="s">${esc((e.page.summary||e.plain).slice(0,160))}</div></div>`).join("")
    || '<div class="hit"><div class="s">no matches</div></div>';
  res.querySelectorAll(".hit[data-id]").forEach(h=>h.onclick=()=>{
    location.hash="#"+h.dataset.id; res.hidden=true; q.value="";});
});
document.addEventListener("keydown",e=>{
  if(e.key==="/" && document.activeElement!==q){e.preventDefault();q.focus();}});
boot();
</script></body></html>
"""

# --------------------------------------------------------------------------
# Standalone export
#
# One self-contained .html: every page's markdown, the manifest, and the
# browser libraries are inlined, so the file renders from file:// with no
# server and no network. Sources are not embedded — code spans stay plain
# text rather than dangling /src/ links.
# --------------------------------------------------------------------------

# url + subresource integrity of the renderer libs. The <script> tags in
# VIEWER_HTML are rebuilt from this and must match byte for byte; export checks.
VENDOR_JS = {
    "marked.min.js": (
        "https://cdnjs.cloudflare.com/ajax/libs/marked/12.0.0/marked.min.js",
        "sha512-tjg8I2d6Fi0OBGz1csmr7RfI4uupYaCfL/RqhVRTS42RMGwfBsjwBGmhzhI"
        "+e2dPmyew8cFkoxnVkGvADDLvbg=="),
    "mermaid.min.js": (
        "https://cdnjs.cloudflare.com/ajax/libs/mermaid/10.9.0/mermaid.min.js",
        "sha512-gx05X612uoaolzJ5Ee/786b3th+qzAm90TOvRwZJwnE8yr0sHQG8eLxdR0/Hbqc"
        "2IFh2mWHzzXk79g3atNSwsQ=="),
    "purify.min.js": (
        "https://cdnjs.cloudflare.com/ajax/libs/dompurify/3.4.11/purify.min.js",
        "sha512-vBe+8DnrK9HGgW5O2AOqY/sJxCkEXEilaOolPs6lx/dxgn9K7dJIsHCOYAJL9Zaq"
        "ImJbeV9MQsLLaSToUWSCXQ=="),
}

def script_tag(url: str, sri: str) -> str:
    return (f'<script src="{url}" integrity="{sri}" '
            f'crossorigin="anonymous"></script>')

def sri_of(data: bytes, sri: str) -> str:
    algo = sri.split("-", 1)[0]
    digest = hashlib.new(algo, data).digest()
    return f"{algo}-" + base64.b64encode(digest).decode()

def vendor_js(root: Path, name: str, url: str, sri: str) -> str:
    """Fetch a renderer lib once, cache it, and verify it against its SRI.

    The bytes get inlined into a file the user mails out, so a corrupted
    download or a tampered cache must fail loudly rather than ship.
    """
    cache = root / WIKI_DIR / "vendor" / name
    if cache.exists():
        data = cache.read_bytes()
    else:
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                data = r.read()
        except Exception as e:
            sys.exit(f"cannot download {name} ({e}).\nA standalone export "
                     f"inlines it. Fetch it once by hand:\n"
                     f"  mkdir -p {cache.parent}\n  curl -fsSL {url} -o {cache}")
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(data)

    actual = sri_of(data, sri)
    if actual != sri:
        sys.exit(f"integrity check failed for {cache}\n  expected {sri}\n"
                 f"  actual   {actual}\nDelete the file and re-run to refetch.")
    return data.decode()

def inline_script(js: str) -> str:
    """Neutralize sequences that would close the enclosing <script> element."""
    return js.replace("</script", "<\\/script")

def export_html(root: Path) -> tuple[str, str]:
    wiki = root / WIKI_DIR / "wiki"
    manifest_path = wiki / "manifest.json"
    if not manifest_path.exists():
        sys.exit("no wiki yet — run `repowiki generate` first")

    manifest = json.loads(manifest_path.read_text())
    pages: dict[str, str] = {}
    for page in manifest["pages"]:
        md = wiki / f"{page['id']}.md"
        if md.exists():
            pages[page["id"]] = md.read_text()
    if not pages:
        sys.exit("no pages to export")
    manifest["pages"] = [p for p in manifest["pages"] if p["id"] in pages]
    manifest["files"] = []      # no source browser in a standalone file

    # `<` can't appear raw inside <script type="application/json">.
    bundle = json.dumps({"manifest": manifest, "pages": pages}) \
        .replace("<", "\\u003c")

    doc = VIEWER_HTML
    for name, (url, sri) in VENDOR_JS.items():
        tag = script_tag(url, sri)
        if tag not in doc:
            sys.exit(f"VIEWER_HTML no longer loads {name} from {url} — "
                     f"update VENDOR_JS to match")
        doc = doc.replace(
            tag, "<script>" + inline_script(vendor_js(root, name, url, sri))
            + "</script>")

    placeholder = '<script id="bundle" type="application/json">null</script>'
    if placeholder not in doc:
        sys.exit("VIEWER_HTML is missing the bundle placeholder")
    doc = doc.replace(
        placeholder,
        f'<script id="bundle" type="application/json">{bundle}</script>')
    doc = doc.replace("<title>repowiki</title>",
                      f"<title>{html.escape(manifest['repo'])} — wiki</title>")
    return doc, f"{root.name}-wiki.html"

def export_cmd(root: Path, out: str | None, as_zip: bool) -> None:
    doc, default_name = export_html(root)
    dest = Path(out) if out else root / WIKI_DIR / default_name
    if as_zip:
        if dest.suffix == ".html":
            dest = dest.with_suffix(".zip")
        dest.parent.mkdir(parents=True, exist_ok=True)
        import zipfile
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(default_name, doc)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(doc)
    kb = dest.stat().st_size / 1024
    print(f"wrote {dest} ({kb:,.0f} KB) — open it anywhere, no server needed")

# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def cmd_init(root: Path) -> None:
    d = root / WIKI_DIR
    d.mkdir(exist_ok=True)
    p = d / "config.json"
    if p.exists():
        print(f"{p} already exists")
    else:
        p.write_text(json.dumps(DEFAULT_CONFIG, indent=2))
        print(f"wrote {p}")
    gi = root / ".gitignore"
    marker = WIKI_DIR + "/"
    if not gi.exists():
        gi.write_text(f"{marker}\n")
        print(f"created .gitignore with {marker}")
    elif marker not in gi.read_text().splitlines():
        with gi.open("a") as f:
            prefix = "" if gi.stat().st_size == 0 else "\n"
            f.write(f"{prefix}{marker}\n")
        print(f"added {marker} to .gitignore")

def main() -> None:
    ap = argparse.ArgumentParser(prog="repowiki", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=".", help="path inside the repo")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    g = sub.add_parser("generate")
    g.add_argument("--full", action="store_true", help="regenerate everything")
    g.add_argument("--quiet", action="store_true")
    g.add_argument("--backend", help="override config backend")
    sub.add_parser("status")
    p = sub.add_parser("plan", help="emit stale modules + page prompts as JSON")
    p.add_argument("--full", action="store_true")
    cp = sub.add_parser("commit-page", help="store a module page (stdin or --file)")
    cp.add_argument("--module", required=True)
    cp.add_argument("--file")
    cp.add_argument("--expected-hash",
                    help="reject the page if module content changed after planning")
    sub.add_parser("overview-prompt", help="print the overview-page prompt")
    co = sub.add_parser("commit-overview", help="store the overview page")
    co.add_argument("--file")
    co.add_argument("--expected-hash",
                    help="reject the overview if repository content changed")
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=8151)
    e = sub.add_parser("export", help="write a standalone, offline single-file wiki")
    e.add_argument("--out", help="output path (default .repowiki/<repo>-wiki.html)")
    e.add_argument("--zip", action="store_true", dest="as_zip",
                   help="wrap the html in a zip, ready to send")
    c = sub.add_parser("chat")
    c.add_argument("question")
    h = sub.add_parser("hook")
    h.add_argument("--yes", action="store_true",
                   help="confirm background model usage without prompting")
    args = ap.parse_args()

    root = repo_root(Path(args.repo))
    cfg = load_config(root)

    if args.cmd == "init":
        cmd_init(root)
    elif args.cmd == "generate":
        if args.backend:
            cfg["backend"] = args.backend
        if cfg["backend"] in ("claude", "claude-context") and not shutil.which("claude"):
            sys.exit("`claude` CLI not found on PATH — install Claude Code, or "
                     "use --backend api / set \"backend\": \"api\" in config")
        generate(root, cfg, full=args.full, quiet=args.quiet)
    elif args.cmd == "status":
        status(root, cfg)
    elif args.cmd == "plan":
        plan_cmd(root, cfg, full=args.full)
    elif args.cmd == "commit-page":
        commit_page(root, cfg, args.module, read_page_input(args),
                    args.expected_hash)
    elif args.cmd == "overview-prompt":
        overview_prompt(root)
    elif args.cmd == "commit-overview":
        commit_overview(root, cfg, read_page_input(args), args.expected_hash)
    elif args.cmd == "serve":
        serve(root, args.port)
    elif args.cmd == "export":
        export_cmd(root, args.out, args.as_zip)
    elif args.cmd == "chat":
        chat(root, cfg, args.question)
    elif args.cmd == "hook":
        install_hook(root, args.yes)

if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(0)
