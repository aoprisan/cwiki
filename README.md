# repowiki

Google Code Wiki, but local and private. A single-file, zero-dependency
Python CLI that generates a structured, navigable, self-regenerating wiki
for any repository on your machine — using **Claude Code headless mode**
(`claude -p`) as the documentation agent, so nothing leaves your existing
Claude setup and there are no extra API keys to manage.

What you get, mirroring the Code Wiki feature set:

| Code Wiki (Google)                  | repowiki                                    |
|-------------------------------------|---------------------------------------------|
| Structured wiki per repo            | Per-module Markdown pages + architecture overview |
| Regenerates after each change       | Content-hash staleness + `post-commit` hook (incremental) |
| Deep links from docs to code        | File paths auto-link to a built-in read-only source browser |
| Architecture / class diagrams       | Mermaid diagrams per module + system diagram on the front page |
| Repo-grounded chat                  | `repowiki chat "question"` grounded in the generated wiki |
| Public repos only (private waitlisted) | **Any local repo. Code never leaves your machine\*** |

\* with the default `claude` backend, module context goes to the Anthropic
API through your Claude Code session — same trust boundary you already use
daily. For fully air-gapped use, point `run_claude` at a local model CLI.

## Requirements

- Python 3.10+ (stdlib only)
- git (optional but recommended — enables fast hashing and `git ls-files`)
- [Claude Code](https://docs.claude.com/en/docs/claude-code) on PATH for the
  default backend, **or** `ANTHROPIC_API_KEY` for `backend: "api"`

## Quickstart

```bash
cp repowiki.py ~/bin/repowiki && chmod +x ~/bin/repowiki   # or alias it

cd ~/work/your-repo
repowiki init                 # writes .repowiki/config.json, gitignores it
repowiki generate             # builds the wiki (incremental on reruns)
repowiki serve                # http://127.0.0.1:8151
repowiki export --zip         # one offline .html, zipped, ready to send
repowiki hook                 # confirm auto-generation after every commit
repowiki chat "how does auth token refresh work?"
```

The viewer renders sanitized Markdown + Mermaid client-side (marked, Mermaid,
and DOMPurify from cdnjs; generated `.md` files remain readable in any editor
or Obsidian). `/` focuses full-page search. Any backticked path that matches a
tracked, included repo file becomes a link into the source browser.

## Sharing a wiki

`repowiki export` inlines every page, the manifest, and all browser
libraries into a single self-contained `.html`. It opens from `file://` with
no server and no network — hand it to someone on a plane. `--zip` wraps it
for mail; `--out` picks the path.

Sources are **not** embedded, so an export never leaks code: it carries the
prose and diagrams only, and backticked paths stay plain text instead of
linking to a source browser that isn't there. The renderer libraries are
verified against their published SRI hashes before they are inlined.

## How it works

1. `git ls-files` → explicit module rules are applied first, package manifests
   (`package.json`, `pyproject.toml`, `Cargo.toml`, `pom.xml`, etc.) define
   semantic boundaries next, and directory grouping handles the remainder.
2. Relative imports, package identities, and local path dependencies produce a
   lightweight cross-module dependency graph. Each module hash includes its
   dependency edges as well as git blob hashes and working-tree changes.
   Only stale modules are regenerated — this is what makes it viable on a
   large monorepo, where a typical commit touches one or two modules.
3. For each stale module, a `claude -p` agent is launched **with cwd at the
   repo root** and told which files belong to the module. It explores them
   itself with Read/Glob/Grep — no context stuffing, so module size barely
   matters. Modules generate in parallel (`workers`).
4. Every page embeds a `<!--SUMMARY-->` block; summaries feed a final
   overview pass that writes the architecture page, system Mermaid diagram,
   module index, and "where to start reading" guide.
5. `chat` ranks pages against your question, sends the overview + top 3
   pages to the backend, and answers with file-path citations.

## Config (`.repowiki/config.json`)

| key                 | default    | notes                                          |
|---------------------|------------|------------------------------------------------|
| `backend`           | `claude`   | `claude` (agentic), `claude-context` (inlined), `api`, `mock` |
| `model`             | `sonnet`   | passed through to the backend                  |
| `workers`           | `4`        | parallel module generations                    |
| `max_module_files`  | `60`       | split threshold; lower = more, smaller pages   |
| `max_context_bytes` | `90000`    | per-module budget for the non-agentic backends |
| `include`/`exclude` | see file   | glob filters over `git ls-files`; AI-assistant config (`.claude/`, `.cursor/`, `CLAUDE.md`, `AGENTS.md`, …) is excluded by default |
| `modules`           | `[]`       | optional explicit module definitions applied before automatic discovery |
| `claude_args`       | `[]`       | extra flags appended to `claude -p`            |

Explicit modules use ordered include/exclude globs. Matching files are removed
from automatic discovery; overlaps and empty matches fail fast:

```json
{
  "modules": [
    {"name": "billing", "include": ["services/billing/**", "shared/money/**"]},
    {"name": "web", "include": "apps/web/**", "exclude": "apps/web/e2e/**"}
  ]
}
```

## Notes for a large monorepo (~1M lines)

- First run is the expensive one; budget it accordingly (hundreds of module
  agents). Everything after is incremental. Start with a subtree:
  `"include": ["services/billing/*", "shared/*"]`, expand once you like the
  output.
- Raise `workers` to taste — module generations are independent. 8–12 is
  fine if your rate limits tolerate it.
- `repowiki status` shows exactly what a run would regenerate, for free.
- `repowiki hook` runs model-backed generation after every commit and can
  consume quota; installation requires confirmation (`hook --yes` in scripts).
- Mixed-stack repos (Scala + Ruby + TS) need no configuration; the agent
  reads whatever is there.
- Pages are plain Markdown in `.repowiki/wiki/` — grep them, index them in
  an FTS5 table, or feed them to other agents as cheap repo context.

## Extending

Obvious next steps, all localized in the code:

- **Better chat retrieval**: swap the keyword ranker in `chat()` for
  SQLite/FTS5 or embeddings.
- **CI mode**: run `repowiki generate --quiet` in CI and publish
  `.repowiki/wiki/` as a static artifact for the whole team.
- **Local models**: `run_claude()` is ~10 lines; point it at any CLI that
  reads a prompt on stdin and prints markdown.

## Claude Code plugin mode

`plan`, `commit-page`, `overview-prompt`, and `commit-overview` exist so an
*in-session* Claude Code agent can be the generation engine (no nested
`claude -p`): `plan` emits stale modules with ready-made page prompts as
JSON; the agent writes each page and hands it back via `commit-page`,
which does the hashing/state/manifest/viewer bookkeeping. See the
companion `repowiki-plugin/` for the packaged skills.

Build it with `./build-plugin.sh` → `dist/repowiki-plugin/` (usable with
`claude --plugin-dir`) and `dist/repowiki-plugin.zip`. The zip is not
committed; `repowiki.py` lives once at the repo root and is vendored into
the plugin at build time.

## Releasing

Pushing a `v*` tag builds the plugin and attaches the zip to a GitHub
release (`.github/workflows/release.yml`):

```bash
git tag v0.1.0 && git push origin v0.1.0
```
