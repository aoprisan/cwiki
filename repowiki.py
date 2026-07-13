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
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.request
import urllib.parse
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

def glob_match(path: str, pattern: str) -> bool:
    """fnmatch against the path and its basename; a pattern with a directory
    component also matches at any depth, so `node_modules/*` excludes nested
    node_modules in a monorepo, not just the top-level one."""
    return (fnmatch.fnmatch(path, pattern)
            or fnmatch.fnmatch(Path(path).name, pattern)
            or ("/" in pattern and fnmatch.fnmatch(path, "*/" + pattern)))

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
        return any(glob_match(f, g) for g in cfg["exclude"])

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
    result = [m for m in modules if m.files]

    # Sanitizing names can collide (for example `a.b` and `a-b`). Preserve
    # readable IDs for the common case and suffix only actual collisions.
    by_id: dict[str, list[Module]] = {}
    for mod in result:
        by_id.setdefault(mod.page_id, []).append(mod)
    for page_id, colliding in by_id.items():
        if len(colliding) > 1:
            for mod in colliding:
                suffix = hashlib.sha256(mod.name.encode()).hexdigest()[:8]
                mod._page_id = f"{page_id}-{suffix}"
    return result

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
    if name.endswith(" (business)"):
        repo = name.removesuffix(" (business)")
        return (f"# {repo} — business logic\n\n<!--SUMMARY-->Mock business "
                f"overview for {repo}, generated for deterministic pipeline "
                f"testing.<!--/SUMMARY-->\n\n## What the business does\n\n"
                f"Mock domain.\n\n## Domain model\n\n```mermaid\nflowchart LR\n"
                f"  A[Entity] --> B[Rule]\n```\n\n## Core business rules\n\n"
                f"- Mock rule\n\n## Key business workflows\n\n1. Mock workflow\n\n"
                f"## Where the rules live\n\n| Business rule or policy | Module |\n"
                f"|---|---|\n| Mock rule | mock |\n")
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
            f"`{path}`\n\n```text\nmock component\n```\n\n## Business logic\n\n"
            f"<!--BUSINESS-->Mock business rules for {name}: domain intent "
            f"emitted for deterministic pipeline testing.<!--/BUSINESS-->\n\n"
            f"- Mock domain rule in `{path}`\n\n"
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

Write a single Markdown wiki page with EXACTLY this shape:

# {name}

<!--SUMMARY-->One dense paragraph (3-5 sentences): what this module is, what
it's responsible for, the key infrastructure it touches, and how it relates
to the rest of the repo.<!--/SUMMARY-->

## Architecture
Lead with one ```mermaid``` block (flowchart or classDiagram) showing the
module's internal structure and its place in the wider system, followed by
at most 2-3 sentences of orientation. Cap the diagram at ~12 nodes — show
the load-bearing pieces, not every file. Keep node labels short and use
only letters, digits, spaces, dots, and dashes inside them; parentheses,
brackets, or other punctuation in labels break rendering.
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
## Business logic
The domain intent behind the code — what business capability this module
provides and the concrete rules, policies, validations, and invariants it
enforces, distinct from the mechanics above. Begin with:
<!--BUSINESS-->One dense paragraph (2-4 sentences): the business capability
this module provides and the key domain rules it enforces.<!--/BUSINESS-->
Then a short bullet list of the specific rules/policies, each naming the file
or symbol that implements it in backticks (e.g. a rate limit, a pricing rule,
an eligibility check, an ordering guarantee). Ground every claim in real code;
if the module is pure plumbing with no domain rules, say so plainly rather
than invent business logic.
## Infrastructure & dependencies
Entry points, config files, env vars, external services, storage, build/run
commands, and inbound/outbound dependencies on other parts of the repo
(imports, calls, shared types). Name concrete symbols and paths. If other
parts of the repo depend on this module or vice versa, end the section with
a "Related modules" bullet list — one exact module directory path per
bullet, plain text without backticks, so the wiki can cross-link the pages.
Omit the list when the module stands alone.
## Gotchas & invariants
Non-obvious behavior, ordering constraints, hidden coupling with other
modules, concurrency hazards, error handling, TODO/FIXME debt. Skip
anything a reader would guess from a quick skim of the code.

Rules: output ONLY the markdown page, no preamble. Show, don't tell: every
section should center on a diagram, code excerpt, or table, with prose only
to connect them. Copy excerpts verbatim from the actual files and prefix
each with its repo-relative path in backticks so the wiki can link it.
Backtick only real repo-relative paths, spelled exactly as they appear in
the repository — the page is validated against the file list and rejected
if it cites a path that does not exist. Be specific and concrete — named
functions, types, routes, tables. Keep prose under ~400 words total;
diagrams, code blocks, and tables do not count.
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
points, core logic, infrastructure). Cap it at ~15 nodes; short labels, no
parentheses or brackets in labels — punctuation in labels breaks rendering.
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
count). Do not invent details the summaries don't support. Spell every
module name exactly as given above — do not rename, merge, or invent
modules; the wiki links index rows to module pages by exact name.
"""

BUSINESS_PROMPT = """\
You are writing the business-logic page of an internal code wiki for the
repository "{repo}". Below are the per-module business-logic summaries — the
domain rules and intent each module encodes. Synthesize them into the domain
rules the whole system enforces. Work only from the summaries; do not invent
rules they don't support.

MODULE: {repo} (business)

MODULE BUSINESS SUMMARIES:
{summaries}

Write a single Markdown page with EXACTLY this shape:

# {repo} — business logic

<!--SUMMARY-->One paragraph: the business this system serves and the core
domain rules it enforces.<!--/SUMMARY-->

## What the business does
2-4 sentences: the domain, the users, and the value the system delivers.
## Domain model
One ```mermaid``` diagram (flowchart or classDiagram) of the core domain
entities and how they relate. Cap it at ~15 nodes; short labels, no
parentheses or brackets in labels — punctuation in labels breaks rendering.
Follow with at most 4 sentences on what the entities mean to the business.
## Core business rules
The load-bearing rules, policies, constraints, and invariants the system
enforces. Prefer a list; state each rule concretely and tie it to the module
that owns it by exact module name.
## Key business workflows
The 1-3 most important end-to-end domain workflows the business accomplishes,
naming the modules each one crosses. Use a ```mermaid``` sequenceDiagram or
flowchart where it clarifies the flow.
## Where the rules live
A markdown table: Business rule or policy | Module. Map each major rule to the
exact module name that implements it.

Rules: output ONLY the markdown, no preamble. Prefer tables and diagrams over
prose; keep prose under ~300 words total (diagrams and tables do not count).
Do not invent rules the summaries don't support. Spell every module name
exactly as given above — do not rename, merge, or invent modules; the wiki
links these to module pages by exact name.
"""

CHAT_PROMPT = """\
You are the Q&A agent for the internal code wiki of repository "{repo}".
Answer the question using the wiki pages below as your primary source. Lead
with the direct answer, then the supporting detail. When you reference
code, cite repo-relative file paths in backticks, and name the wiki page(s)
the answer came from. If the wiki doesn't contain the answer, say exactly
what is missing rather than guessing; the wiki may also lag the code, so
flag anything that looks out of date.

QUESTION: {question}

WIKI PAGES:
{pages}
"""

# --------------------------------------------------------------------------
# Generation
# --------------------------------------------------------------------------

def build_module_prompt(root: Path, mod: Module, cfg: dict) -> str:
    filelist = "\n".join(f"- {f}" for f in mod.files[:400])
    example = mod.files[0] if mod.files else "src/main.rs"
    if cfg["backend"] in ("claude",):
        return MODULE_PROMPT_AGENT.format(name=mod.name, filelist=filelist,
                                          example=example)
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
                                        contents="".join(chunks))

def extract_block(md: str, tag: str) -> str:
    """Pull a delimited <!--TAG-->…<!--/TAG--> block, whitespace-collapsed."""
    m = re.search(rf"<!--{tag}-->(.*?)<!--/{tag}-->", md, re.S)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""

def extract_summary(md: str) -> str:
    s = extract_block(md, "SUMMARY")
    if s:
        return s
    for line in md.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return line[:300]
    return ""

def extract_business(md: str) -> str:
    return extract_block(md, "BUSINESS")

MODULE_HEADINGS = (
    "## Architecture",
    "## Key flows",
    "## Key components",
    "## Business logic",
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

BUSINESS_HEADINGS = (
    "## What the business does",
    "## Domain model",
    "## Core business rules",
    "## Key business workflows",
    "## Where the rules live",
)

def validate_page(md: str, *, module: Module | None = None,
                  overview: bool = False, business: bool = False,
                  known_files: set[str] | None = None) -> None:
    """Reject incomplete model output before it can be marked fresh."""
    kind = ("business" if business else
            "overview" if overview else f"module {module.name!r}")
    if not md.lstrip().startswith("# "):
        raise ValueError(f"{kind} page must start with a level-one heading")
    summary = extract_summary(md)
    if len(summary) < 20 or "<!--SUMMARY-->" not in md or "<!--/SUMMARY-->" not in md:
        raise ValueError(f"{kind} page is missing a substantive SUMMARY block")
    required = (BUSINESS_HEADINGS if business else
                OVERVIEW_HEADINGS if overview else MODULE_HEADINGS)
    missing = [heading for heading in required if heading not in md]
    if missing:
        raise ValueError(f"{kind} page is missing headings: {', '.join(missing)}")
    if not re.search(r"```mermaid\s*\n", md):
        raise ValueError(f"{kind} page must contain a Mermaid diagram")
    if module is not None:
        biz = extract_business(md)
        if (len(biz) < 20 or "<!--BUSINESS-->" not in md
                or "<!--/BUSINESS-->" not in md):
            raise ValueError(
                f"module {module.name!r} page is missing a substantive "
                "BUSINESS block")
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
    modules = group_modules(files, cfg["max_module_files"])
    state = load_state(root)
    wiki = root / WIKI_DIR / "wiki"
    wiki.mkdir(parents=True, exist_ok=True)

    stale: list[tuple[Module, str]] = []
    fresh_names = set()
    for mod in modules:
        h = git_hash_of(root, mod.files)
        prev = state["modules"].get(mod.name, {})
        if full or prev.get("hash") != h or not (wiki / f"{mod.page_id}.md").exists():
            stale.append((mod, h))
        else:
            fresh_names.add(mod.name)

    # prune modules that no longer exist
    removed = prune_removed(root, state, modules)

    if not quiet:
        print(f"{len(modules)} modules, {len(stale)} stale, "
              f"{len(fresh_names)} up to date")

    errors: list[str] = []

    def work(item: tuple[Module, str]) -> None:
        mod, h = item
        try:
            prompt = build_module_prompt(root, mod, cfg)
            md = call_llm(prompt, cfg, root)
            if not md.strip().startswith("#"):
                md = f"# {mod.name}\n\n{md}"
            validate_page(md, module=mod, known_files=set(files))
            (wiki / f"{mod.page_id}.md").write_text(md)
            state["modules"][mod.name] = {
                "hash": h, "page_id": mod.page_id,
                "summary": extract_summary(md),
                "business_summary": extract_business(md),
                "files": mod.files, "generated_at": int(time.time()),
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

    # Overview page: regenerate whenever anything changed (or missing).
    # A removal alone stales it too — its module index must drop the entry.
    overview_path = wiki / "overview.md"
    need_overview = bool(stale or removed or full or not overview_path.exists())
    if need_overview and not errors:
        summaries = "\n".join(
            f"- **{name}**: {info.get('summary','(no summary)')}"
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

    # Business-logic page: synthesized from the per-module BUSINESS blocks the
    # same way the overview is synthesized from SUMMARY blocks.
    business_path = wiki / "business.md"
    need_business = bool(stale or removed or full or not business_path.exists())
    if need_business and not errors:
        summaries = "\n".join(
            f"- **{name}**: {info.get('business_summary','(no business summary)')}"
            for name, info in sorted(state["modules"].items()))
        try:
            md = call_llm(BUSINESS_PROMPT.format(repo=root.name,
                                                 summaries=summaries), cfg, root)
            validate_page(md, business=True)
            business_path.write_text(md)
            if not quiet:
                print("  ✓ business")
        except Exception as e:
            errors.append(f"business: {e}")
            if not quiet:
                print(f"  ✗ business: {e}", file=sys.stderr)
    elif need_business and errors and not quiet:
        print("  - business skipped because one or more module pages failed",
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
    # A readable, slash-free module label renders as a clean top-level nav link
    # in the viewer, pinned just under the overview. Only list it once the page
    # exists, so a manifest written before the page has no dead link.
    if (root / WIKI_DIR / "wiki" / "business.md").exists():
        pages.append({"id": "business",
                      "title": f"{root.name} — business logic",
                      "summary": "", "module": "Business logic"})
    for name, info in sorted(state["modules"].items()):
        pages.append({"id": info["page_id"], "title": name,
                      "summary": info.get("summary", ""),
                      "generated_at": info.get("generated_at", 0),
                      "module": name})
    manifest = {"repo": root.name, "generated": int(time.time()),
                "pages": pages, "files": files}
    (root / WIKI_DIR / "wiki" / "manifest.json").write_text(
        json.dumps(manifest, indent=1))

def status(root: Path, cfg: dict) -> None:
    files = list_files(root, cfg)
    modules = group_modules(files, cfg["max_module_files"])
    state = load_state(root)
    for mod in modules:
        h = git_hash_of(root, mod.files)
        prev = state["modules"].get(mod.name, {})
        mark = "fresh" if prev.get("hash") == h else "STALE"
        print(f"  [{mark}] {mod.name}  ({len(mod.files)} files)")
    for name, _ in removed_modules(state, modules):
        print(f"  [REMOVED] {name}")

# --------------------------------------------------------------------------
# Token-cost estimation (free — no LLM calls)
#
# A heuristic order-of-magnitude price tag for the next run, computable from
# file sizes and the prompt templates alone: ~4 bytes of code/prose per
# token, a bounded page as output. Agentic runs (backend `claude`, plugin
# mode) read module sources themselves, so their input estimate charges the
# full text-like source bytes on top of the prompt; context backends are
# charged the prompt actually built, already capped by max_context_bytes.
# --------------------------------------------------------------------------

BYTES_PER_TOKEN = 4
PAGE_OUTPUT_TOKENS = 1500       # ~400 words of prose + diagrams/tables/code
OVERVIEW_OUTPUT_TOKENS = 1200
BUSINESS_OUTPUT_TOKENS = 1200
FALLBACK_SUMMARY_BYTES = 350    # for overview inputs not yet generated

def approx_tokens(nbytes: int) -> int:
    return -(-nbytes // BYTES_PER_TOKEN)

def module_source_bytes(root: Path, mod: Module) -> int:
    total = 0
    for f in mod.files:
        if not looks_texty(f):
            continue
        try:
            total += (root / f).stat().st_size
        except OSError:
            pass
    return total

def estimate_module_tokens(root: Path, mod: Module, cfg: dict,
                           agentic: bool | None = None) -> dict:
    if agentic is None:
        agentic = cfg["backend"] == "claude"
    prompt_cfg = dict(cfg, backend="claude") if agentic else cfg
    nbytes = len(build_module_prompt(root, mod, prompt_cfg).encode())
    if agentic:
        nbytes += module_source_bytes(root, mod)
    return {"input": approx_tokens(nbytes), "output": PAGE_OUTPUT_TOKENS}

def estimate_overview_tokens(state: dict, modules: list[Module]) -> dict:
    nbytes = len(OVERVIEW_PROMPT.encode())
    for mod in modules:
        summary = state["modules"].get(mod.name, {}).get("summary", "")
        nbytes += len(summary.encode()) or FALLBACK_SUMMARY_BYTES
    return {"input": approx_tokens(nbytes), "output": OVERVIEW_OUTPUT_TOKENS}

def estimate_business_tokens(state: dict, modules: list[Module]) -> dict:
    nbytes = len(BUSINESS_PROMPT.encode())
    for mod in modules:
        b = state["modules"].get(mod.name, {}).get("business_summary", "")
        nbytes += len(b.encode()) or FALLBACK_SUMMARY_BYTES
    return {"input": approx_tokens(nbytes), "output": BUSINESS_OUTPUT_TOKENS}

def estimate_cmd(root: Path, cfg: dict, full: bool, as_json: bool) -> None:
    state = load_state(root)
    wiki = root / WIKI_DIR / "wiki"
    modules = current_modules(root, cfg)
    removed = removed_modules(state, modules)
    stale = []
    for mod in modules:
        h = git_hash_of(root, mod.files)
        prev = state["modules"].get(mod.name, {})
        if full or prev.get("hash") != h \
                or not (wiki / f"{mod.page_id}.md").exists():
            est = estimate_module_tokens(root, mod, cfg)
            stale.append({"module": mod.name, "files": len(mod.files), **est})
    overview_stale = bool(stale or removed
                          or not (wiki / "overview.md").exists())
    overview = estimate_overview_tokens(state, modules) if overview_stale else None
    business_stale = bool(stale or removed
                          or not (wiki / "business.md").exists())
    business = estimate_business_tokens(state, modules) if business_stale else None
    total_in = (sum(e["input"] for e in stale)
                + (overview["input"] if overview else 0)
                + (business["input"] if business else 0))
    total_out = (sum(e["output"] for e in stale)
                 + (overview["output"] if overview else 0)
                 + (business["output"] if business else 0))
    if as_json:
        print(json.dumps({
            "backend": cfg["backend"], "stale": stale, "overview": overview,
            "business": business,
            "estimated_input_tokens": total_in,
            "estimated_output_tokens": total_out,
            "estimated_total_tokens": total_in + total_out,
        }, indent=1))
        return
    if not stale and not overview_stale and not business_stale:
        print("wiki is up to date — a run would make no LLM calls (0 tokens)")
        return
    for e in stale:
        print(f"  {e['module']}  ({e['files']} files)  "
              f"~{e['input']:,} in + ~{e['output']:,} out")
    if overview:
        print(f"  (overview)  ~{overview['input']:,} in + "
              f"~{overview['output']:,} out")
    if business:
        print(f"  (business)  ~{business['input']:,} in + "
              f"~{business['output']:,} out")
    print(f"~{total_in + total_out:,} tokens total "
          f"(~{total_in:,} input + ~{total_out:,} output), "
          f"backend={cfg['backend']}")
    print("heuristic (~4 bytes/token); excludes system-prompt and tool "
          "overhead of agentic runs — treat as an order of magnitude")

# --------------------------------------------------------------------------
# Plumbing for in-session agents (Claude Code plugin mode)
#
# `plan` emits the stale modules plus ready-to-use page prompts as JSON;
# an in-session agent (which already has Read/Glob/Grep) writes each page
# itself and hands it back via `commit-page` / `commit-overview`, which do
# the deterministic bookkeeping: hashing, state, manifest, viewer.
# --------------------------------------------------------------------------

def current_modules(root: Path, cfg: dict) -> list[Module]:
    return group_modules(list_files(root, cfg), cfg["max_module_files"])

def module_snapshot_hash(root: Path, modules: list[Module]) -> str:
    snapshot = "\n".join(
        f"{mod.name}\0{git_hash_of(root, mod.files)}" for mod in modules)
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
    removed = removed_modules(state, modules)
    out = {"repo": root.name, "wiki_dir": str(wiki), "stale": [],
           "fresh": [], "removed": [name for name, _ in removed],
           "overview_hash": module_snapshot_hash(root, modules)}
    for mod in modules:
        h = git_hash_of(root, mod.files)
        prev = state["modules"].get(mod.name, {})
        if full or prev.get("hash") != h \
                or not (wiki / f"{mod.page_id}.md").exists():
            filelist = "\n".join(f"- {f}" for f in mod.files[:400])
            out["stale"].append({
                "module": mod.name, "page_id": mod.page_id,
                "files": mod.files, "hash": h,
                # plugin-mode agents read the sources themselves, like the
                # `claude` backend, whatever the config says
                "estimated_tokens": estimate_module_tokens(
                    root, mod, cfg, agentic=True),
                "prompt": MODULE_PROMPT_AGENT.format(
                    name=mod.name, filelist=filelist,
                    example=mod.files[0] if mod.files else "src/main.rs"),
            })
        else:
            out["fresh"].append(mod.name)
    out["overview_stale"] = bool(
        out["stale"] or removed or not (wiki / "overview.md").exists())
    out["business_stale"] = bool(
        out["stale"] or removed or not (wiki / "business.md").exists())
    total = sum(e["estimated_tokens"]["input"] + e["estimated_tokens"]["output"]
                for e in out["stale"])
    if out["overview_stale"]:
        ov = estimate_overview_tokens(state, modules)
        total += ov["input"] + ov["output"]
    if out["business_stale"]:
        bz = estimate_business_tokens(state, modules)
        total += bz["input"] + bz["output"]
    out["estimated_total_tokens"] = total
    print(json.dumps(out, indent=1))

def read_page_input(args) -> str:
    md = Path(args.file).read_text() if args.file else sys.stdin.read()
    if not md.strip():
        sys.exit("empty page content")
    return md

def commit_page(root: Path, cfg: dict, module: str, md: str,
                expected_hash: str | None = None) -> None:
    modules = current_modules(root, cfg)
    match = next((m for m in modules if m.name == module), None)
    if match is None:
        sys.exit(f"unknown module {module!r} — run `repowiki plan` for the "
                 f"current module list")
    if not md.strip().startswith("#"):
        md = f"# {module}\n\n{md}"
    current_hash = git_hash_of(root, match.files)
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
        "summary": extract_summary(md),
        "business_summary": extract_business(md), "files": match.files,
        "generated_at": int(time.time()),
    }
    prune_removed(root, state, modules)
    save_state(root, state)
    write_manifest(root, state, list_files(root, cfg))
    write_viewer(root)
    print(f"committed {match.page_id}.md")

def overview_prompt(root: Path) -> None:
    cfg = load_config(root)
    state = load_state(root)
    modules = current_modules(root, cfg)
    current = {m.name for m in modules}
    active = {name: info for name, info in state["modules"].items()
              if name in current}
    if not active:
        sys.exit("no module pages yet — commit module pages first")
    stale = [m.name for m in modules
             if active.get(m.name, {}).get("hash") != git_hash_of(root, m.files)]
    if stale:
        sys.exit("module pages are stale or missing — commit them first: "
                 + ", ".join(stale))
    summaries = "\n".join(
        f"- **{name}**: {info.get('summary', '(no summary)')}"
        for name, info in sorted(active.items()))
    print(OVERVIEW_PROMPT.format(repo=root.name, summaries=summaries))

def commit_overview(root: Path, cfg: dict, md: str,
                    expected_hash: str | None = None) -> None:
    state = load_state(root)
    modules = current_modules(root, cfg)
    current_hash = module_snapshot_hash(root, modules)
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
    (wiki / "overview.md").write_text(md)
    save_state(root, state)
    write_manifest(root, state, list_files(root, cfg))
    write_viewer(root)
    print("committed overview.md")

def business_prompt(root: Path) -> None:
    cfg = load_config(root)
    state = load_state(root)
    modules = current_modules(root, cfg)
    current = {m.name for m in modules}
    active = {name: info for name, info in state["modules"].items()
              if name in current}
    if not active:
        sys.exit("no module pages yet — commit module pages first")
    stale = [m.name for m in modules
             if active.get(m.name, {}).get("hash") != git_hash_of(root, m.files)]
    if stale:
        sys.exit("module pages are stale or missing — commit them first: "
                 + ", ".join(stale))
    summaries = "\n".join(
        f"- **{name}**: {info.get('business_summary', '(no business summary)')}"
        for name, info in sorted(active.items()))
    print(BUSINESS_PROMPT.format(repo=root.name, summaries=summaries))

def commit_business(root: Path, cfg: dict, md: str,
                    expected_hash: str | None = None) -> None:
    state = load_state(root)
    modules = current_modules(root, cfg)
    current_hash = module_snapshot_hash(root, modules)
    if expected_hash is not None and current_hash != expected_hash:
        sys.exit("repository changed after planning the business page — re-plan "
                 f"(expected {expected_hash}, found {current_hash})")
    try:
        validate_page(md, business=True)
    except ValueError as e:
        sys.exit(f"invalid business page: {e}")
    wiki = root / WIKI_DIR / "wiki"
    wiki.mkdir(parents=True, exist_ok=True)
    prune_removed(root, state, modules)
    (wiki / "business.md").write_text(md)
    save_state(root, state)
    write_manifest(root, state, list_files(root, cfg))
    write_viewer(root)
    print("committed business.md")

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
               " " + " ".join(info.get("files", []))).lower()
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
  --bg:#0e1217; --panel:#141a21; --sink:#0b1016; --line:#212a34; --line-2:#2b3542;
  --ink:#ced5dd; --dim:#727c88; --faint:#4b5563;
  --amber:#f4b63e; --amber-2:#b9822a; --cyan:#6ad4c6; --cyan-2:#3f8f86;
  --code:#0c1117;
  --mono:ui-monospace,"SF Mono",SFMono-Regular,Menlo,"JetBrains Mono",Consolas,"Liberation Mono",monospace;
  --sans:system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);
  font:15px/1.65 var(--sans);-webkit-font-smoothing:antialiased;
  display:grid;grid-template-columns:288px minmax(0,1fr);min-height:100vh}
::selection{background:rgba(244,182,62,.24)}

/* sidebar */
aside{background:linear-gradient(180deg,var(--panel),var(--sink));
  border-right:1px solid var(--line);position:sticky;top:0;height:100vh;
  overflow-y:auto;display:flex;flex-direction:column}
aside::-webkit-scrollbar{width:9px}
aside::-webkit-scrollbar-thumb{background:var(--line-2);border-radius:9px}
.brand{padding:20px 20px 16px;border-bottom:1px solid var(--line)}
.brand h1{margin:0;display:flex;align-items:center;gap:9px;
  font:600 13px/1 var(--mono);letter-spacing:.24em;text-transform:uppercase;
  color:var(--ink)}
.brand h1 .pulse{width:7px;height:7px;border-radius:50%;background:var(--amber);
  box-shadow:0 0 0 0 rgba(244,182,62,.5);animation:pulse 2.6s ease-out infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(244,182,62,.5)}
  70%{box-shadow:0 0 0 7px rgba(244,182,62,0)}100%{box-shadow:0 0 0 0 rgba(244,182,62,0)}}
.brand .repo{color:var(--amber);font:12px var(--mono);margin-top:11px;
  word-break:break-all}
.brand .stamp{color:var(--dim);font:11px var(--mono);margin-top:3px;
  letter-spacing:.02em}
.search{padding:14px 16px 8px}
.search input{width:100%;background:var(--code);border:1px solid var(--line);
  color:var(--ink);border-radius:7px;padding:8px 11px;font:12.5px var(--mono)}
.search input::placeholder{color:var(--faint);letter-spacing:.06em}
.search input:focus{outline:none;border-color:var(--amber-2);
  box-shadow:0 0 0 3px rgba(244,182,62,.12)}

/* module tree */
nav.tree{padding:4px 10px 44px;flex:1}
.grp{margin:17px 0 5px;padding:0 8px;display:flex;align-items:center;gap:9px;
  font:600 10.5px var(--mono);letter-spacing:.16em;text-transform:uppercase;
  color:var(--dim)}
.grp::after{content:"";flex:1;height:1px;background:var(--line)}
nav.tree a{position:relative;display:block;padding:5px 10px 5px 14px;
  border-radius:6px;color:var(--ink);text-decoration:none;font:12.5px var(--mono);
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
nav.tree a.ov{color:var(--ink);font-weight:600;margin-bottom:4px}
nav.tree a.sub{padding-left:26px;color:var(--dim)}
nav.tree a.sub::before{content:"";position:absolute;left:15px;top:0;bottom:0;
  width:1px;background:var(--line)}
nav.tree a:hover{background:var(--code);color:var(--ink)}
nav.tree a.active{background:rgba(244,182,62,.10);color:var(--amber)}
nav.tree a.active::after{content:"";position:absolute;left:0;top:6px;bottom:6px;
  width:2px;border-radius:2px;background:var(--amber)}

/* main + reading column */
main{display:grid;grid-template-columns:minmax(0,1fr) 200px;gap:52px;
  padding:40px 52px 120px;align-items:start}
.col{min-width:0;max-width:840px}
.crumb{font:11.5px var(--mono);letter-spacing:.06em;color:var(--dim);
  margin-bottom:14px}
.crumb b{color:var(--amber);font-weight:600}
article h1{font:600 27px/1.3 var(--mono);letter-spacing:-.005em;color:var(--ink);
  margin:0 0 20px;padding-bottom:16px;border-bottom:1px solid var(--line);
  word-break:break-word}
article h2{font:600 13px var(--mono);letter-spacing:.14em;text-transform:uppercase;
  color:var(--amber);margin:46px 0 14px;padding-left:14px;position:relative;
  scroll-margin-top:24px}
article h2::before{content:"";position:absolute;left:0;top:1px;bottom:1px;width:3px;
  border-radius:2px;background:var(--amber);opacity:.6}
article h3{font:600 15px var(--sans);color:var(--ink);margin:28px 0 10px}
article p{margin:14px 0}
article a{color:var(--cyan);text-decoration:none;
  border-bottom:1px solid var(--cyan-2)}
article a:hover{border-bottom-color:var(--cyan)}
article ul,article ol{padding-left:22px}
article li{margin:5px 0}
code{background:var(--code);border:1px solid var(--line);border-radius:4px;
  padding:1px 5px;font:12.5px var(--mono);color:#e7c98a}
a code{color:inherit}
pre{background:var(--code);border:1px solid var(--line);
  border-left:2px solid var(--amber-2);border-radius:8px;padding:15px 16px;
  overflow-x:auto;margin:16px 0}
pre code{background:none;border:none;padding:0;color:var(--ink)}
blockquote{margin:16px 0;padding:2px 16px;border-left:2px solid var(--line-2);
  color:var(--dim)}
table{border-collapse:collapse;width:100%;font-size:13.5px;margin:16px 0}
th,td{border:1px solid var(--line);padding:8px 11px;text-align:left;
  vertical-align:top}
th{background:var(--code);color:var(--amber);font:600 11.5px var(--mono);
  letter-spacing:.06em;text-transform:uppercase}
tr:nth-child(even) td{background:rgba(255,255,255,.015)}
.mermaid{background:var(--sink);border:1px solid var(--line);border-radius:10px;
  padding:18px;margin:20px 0;text-align:center;overflow-x:auto}
hr{border:none;border-top:1px solid var(--line);margin:32px 0}

/* on-this-page channel list */
.toc{position:sticky;top:40px;font:12px var(--mono);
  max-height:calc(100vh - 80px);overflow-y:auto}
.toc .lbl{color:var(--dim);letter-spacing:.16em;text-transform:uppercase;
  font-size:10px;padding-bottom:10px;border-bottom:1px solid var(--line);
  margin-bottom:8px}
.toc a{display:block;padding:5px 0 5px 12px;color:var(--dim);text-decoration:none;
  border-left:2px solid var(--line);line-height:1.4}
.toc a:hover{color:var(--ink)}
.toc a.on{color:var(--amber);border-left-color:var(--amber)}

/* search results */
.results{padding:2px 12px 8px}
.results .hit{padding:9px 10px;border-radius:6px;cursor:pointer}
.results .hit:hover{background:var(--code)}
.results .hit .t{color:var(--amber);font:12.5px var(--mono)}
.results .hit .s{color:var(--dim);font-size:12px;margin-top:2px;line-height:1.45}
.empty{color:var(--dim);padding:60px 20px;text-align:center;font:13px var(--mono);
  letter-spacing:.06em}
:focus-visible{outline:2px solid var(--amber);outline-offset:2px;border-radius:3px}

@media (prefers-reduced-motion:reduce){html{scroll-behavior:auto}
  *{animation:none!important;transition:none!important}}
@media (max-width:1160px){main{grid-template-columns:minmax(0,1fr)}.toc{display:none}}
@media (max-width:860px){body{grid-template-columns:1fr}
  aside{position:static;height:auto}main{padding:28px 22px 80px}}
</style></head><body>
<aside>
  <div class="brand"><h1>repowiki<i class="pulse" aria-hidden="true"></i></h1>
    <div class="repo" id="repoName"></div>
    <div class="stamp" id="stamp"></div></div>
  <div class="search"><input id="q" placeholder="search  /" autocomplete="off"
    aria-label="Search pages"></div>
  <div class="results" id="results" hidden></div>
  <nav id="nav" class="tree" aria-label="Modules"></nav>
</aside>
<main>
  <div class="col">
    <div class="crumb" id="crumb"></div>
    <article id="content"><div class="empty">loading…</div></article>
  </div>
  <nav class="toc" id="toc" aria-label="On this page"></nav>
</main>
<script>
mermaid.initialize({startOnLoad:false, securityLevel:"strict", theme:"dark",
  htmlLabels:false, flowchart:{htmlLabels:false}, class:{htmlLabels:false},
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
  const mods = M.pages.filter(p=>p.id!=="overview");
  const link=(p,label,cls)=>`<a href="#${p.id}" data-id="${p.id}" class="${cls}"
    title="${esc(p.summary||p.module)}">${esc(label)}</a>`;
  const tops=[]; const seen=new Set();
  mods.forEach(p=>{const t=p.module.split("/")[0];
    if(!seen.has(t)){seen.add(t);tops.push(t);}});
  let html = M.pages.some(p=>p.id==="overview")
    ? link({id:"overview",module:"overview",summary:"system overview"},
        "○ system overview","ov") : "";
  tops.forEach(t=>{
    const members = mods.filter(p=>p.module.split("/")[0]===t);
    if(members.length===1 && members[0].module===t){
      html += link(members[0], t, "solo");        // standalone repo, no header
    }else{
      html += `<div class="grp">${esc(t)}</div>`;   // repo header + children
      members.forEach(p=>{
        const bare = p.module===t;
        html += link(p, bare ? "index" : p.module.slice(t.length+1), "sub");
      });
    }
  });
  nav.innerHTML = html;
  window.addEventListener("hashchange", route);
  route();
}
function esc(s){return (s||"").replace(/[&<>"]/g,
  c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]))}

async function route(){
  const id = location.hash.slice(1) || "overview";
  document.querySelectorAll("#nav a").forEach(a=>
    a.classList.toggle("active", a.dataset.id===id));
  setCrumb(id);
  const el = document.getElementById("content");
  try{
    const md = await loadPage(id);
    const rendered=marked.parse(md.replace(/<!--SUMMARY-->|<!--\/SUMMARY-->/g,""));
    el.innerHTML=DOMPurify.sanitize(rendered, {
      USE_PROFILES:{html:true}, FORBID_TAGS:["style","form"]});
    linkifyPaths(el);
    renderMermaid(el);
    crossLink(el);
    buildToc();
    window.scrollTo(0,0);
  }catch(e){ el.innerHTML = '<div class="empty">page not found</div>';
    document.getElementById("toc").innerHTML=""; }
}

// module path as breadcrumb: vpp-trading › vpp-trading-core (last segment lit)
function setCrumb(id){
  const c = document.getElementById("crumb");
  if(id==="overview"){ c.innerHTML = "○ system overview"; return; }
  const p = M.pages.find(x=>x.id===id);
  if(!p){ c.textContent=""; return; }
  const parts = p.module.split("/");
  c.innerHTML = parts.map((s,i)=>
    i===parts.length-1 ? `<b>${esc(s)}</b>` : esc(s)).join(" › ");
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

// right-rail "on this page" list, built from the page's H2 sections
let tocObs=null;
function slug(s){return s.toLowerCase().replace(/[^a-z0-9]+/g,"-")
  .replace(/^-|-$/g,"");}
function buildToc(){
  const toc=document.getElementById("toc");
  const hs=[...document.querySelectorAll("#content h2")];
  if(tocObs){tocObs.disconnect();tocObs=null;}
  if(hs.length<2){toc.innerHTML="";return;}
  hs.forEach((h,i)=>{ if(!h.id) h.id="s-"+(slug(h.textContent)||i); });
  toc.innerHTML='<div class="lbl">On this page</div>'+
    hs.map(h=>`<a href="#" data-t="${h.id}">${esc(h.textContent)}</a>`).join("");
  toc.querySelectorAll("a[data-t]").forEach(a=>a.onclick=e=>{
    e.preventDefault();
    document.getElementById(a.dataset.t)?.scrollIntoView({block:"start"});});
  const links=new Map([...toc.querySelectorAll("a[data-t]")]
    .map(a=>[a.dataset.t,a]));
  tocObs=new IntersectionObserver(ents=>{ ents.forEach(en=>{
    if(en.isIntersecting){ links.forEach(l=>l.classList.remove("on"));
      links.get(en.target.id)?.classList.add("on"); } });
  },{rootMargin:"0px 0px -78% 0px"});
  hs.forEach(h=>tocObs.observe(h));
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
      return {page:p, plain, hay:(p.module+" "+(p.summary||"")+" "+plain).toLowerCase()};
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
    est = sub.add_parser("estimate",
                         help="estimate token cost of the next run (free, no LLM calls)")
    est.add_argument("--full", action="store_true",
                     help="estimate a full regeneration")
    est.add_argument("--json", action="store_true", dest="as_json")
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
    sub.add_parser("business-prompt",
                   help="print the business-logic-page prompt")
    cb = sub.add_parser("commit-business", help="store the business-logic page")
    cb.add_argument("--file")
    cb.add_argument("--expected-hash",
                    help="reject the page if repository content changed")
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
    elif args.cmd == "estimate":
        estimate_cmd(root, cfg, full=args.full, as_json=args.as_json)
    elif args.cmd == "plan":
        plan_cmd(root, cfg, full=args.full)
    elif args.cmd == "commit-page":
        commit_page(root, cfg, args.module, read_page_input(args),
                    args.expected_hash)
    elif args.cmd == "overview-prompt":
        overview_prompt(root)
    elif args.cmd == "commit-overview":
        commit_overview(root, cfg, read_page_input(args), args.expected_hash)
    elif args.cmd == "business-prompt":
        business_prompt(root)
    elif args.cmd == "commit-business":
        commit_business(root, cfg, read_page_input(args), args.expected_hash)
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
