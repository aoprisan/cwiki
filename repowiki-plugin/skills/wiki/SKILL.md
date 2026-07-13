---
name: wiki
description: Generate, update, or serve a local private Code Wiki for the current repository (per-module pages, architecture overview, Mermaid diagrams, incremental regeneration). Use this whenever the user asks to document the codebase, generate or update a wiki, create onboarding or architecture docs, "explain the repo in writing", refresh docs after a refactor, or mentions repowiki — even if they don't say the word "wiki". Also use when the user asks to serve or view the repo's documentation site.
---

# repowiki — generate & maintain the wiki

This skill turns the current repository into a structured, navigable wiki:
one page per module (each with a `## Business logic` section) plus an
architecture overview and a repo-wide business-logic page, all stored under
`.repowiki/wiki/` and viewable via a local server. The helper script at
`scripts/repowiki.py` (relative to this SKILL.md) handles everything
deterministic — module grouping, content-hash staleness, state, manifest,
HTML viewer. **You** (and your subagents) write the actual pages, because
you already have Read/Glob/Grep in this session. Never shell out to
`claude -p` from inside a session; that is what the standalone tool does,
not the plugin.

Run all commands from the repository root. Initialize the plugin script and a
repo-local, ignored work directory once at the start:

```bash
RW="${CLAUDE_PLUGIN_ROOT}/skills/wiki/scripts/repowiki.py"
WORK=".repowiki/tmp"
mkdir -p "$WORK"
```

## Workflow

### 1. Initialize (first run only)

If `.repowiki/config.json` does not exist:

```bash
python3 "$RW" init
```

Defaults are sane. For huge repos or unusual layouts, `exclude`/`include`
globs and `max_module_files` in `.repowiki/config.json` control module
granularity — adjust only if the plan in step 2 looks wrong (e.g. one
giant module, or hundreds of tiny ones).

### 2. Plan

```bash
python3 "$RW" plan          # add --full to force everything stale
```

This prints JSON: `stale` (modules needing pages, each with `module`,
`page_id`, `hash`, `files`, `estimated_tokens`, and a ready-to-use
`prompt`), `fresh` (up to date), `removed`, `overview_hash`,
`overview_stale`, `business_stale`, and `estimated_total_tokens`. If `stale`
is empty and both `overview_stale` and `business_stale` are false, tell the
user the wiki is current and skip to step 6. Removed modules or a missing
overview/business page still require steps 4–5.

Sanity-check the module split against the repo layout before generating.
If it's clearly wrong, fix config globs and re-plan rather than writing
pages for a bad decomposition.

**Before writing any pages**, tell the user the estimated cost of this run:
`estimated_total_tokens` from the plan (a free heuristic — roughly 4 bytes
per token over the prompts plus the source files the page agents will read,
plus bounded page output; actual usage varies with agent exploration). If
the estimate is large (say above ~300k tokens), ask whether to proceed,
narrow the `include` globs, or generate only a subset of modules first.
`python3 "$RW" estimate` prints the same numbers on demand without the
prompts.

### 3. Write module pages

For each stale module, produce the page by following its `prompt` exactly
(it specifies the required structure, the `<!--SUMMARY-->` block, and the
Mermaid rules). Actually read the module's files first — pages must be
grounded in real code, with repo-relative paths in backticks.

- **Few modules (≤3):** write them yourself, sequentially.
- **Many modules:** spawn parallel subagents, one per module, in batches of
  roughly 4–6. Give each subagent the module's `prompt` verbatim plus the
  instruction to save its markdown to `$WORK/<page_id>.md` and output
  nothing else. Before committing a subagent's page, check the file exists
  and is non-empty.

Commit each page as soon as it is finished — don't wait for the whole
batch. A commit recomputes the module hash, updates state, and rebuilds
the manifest and viewer:

```bash
python3 "$RW" commit-page --module "<module name>" \
  --expected-hash "<hash from plan>" --file "$WORK/<page_id>.md"
```

`--module` must match the `module` field from the plan exactly
(e.g. `services/billing`, or `(root)`). Two ways a commit fails, both
recoverable — never bypass them:

- **"changed after planning"** — the source moved under you. Discard that
  page, re-plan, and regenerate it from the new prompt (and new hash).
- **"invalid page"** — structural validation rejected the output. Fix the
  page and re-commit:

| Rejection says | Fix |
|---|---|
| missing a substantive SUMMARY block | add `<!--SUMMARY-->…<!--/SUMMARY-->` (3–5 real sentences) right under the H1 |
| missing a substantive BUSINESS block | add `<!--BUSINESS-->…<!--/BUSINESS-->` (2–4 real sentences) inside the `## Business logic` section |
| missing headings | every `##` heading named in the prompt must appear verbatim |
| must contain a Mermaid diagram | add at least one ` ```mermaid ` block |
| must cite at least one module file | backtick a real path from the module's `files` list |
| cites unknown repository paths | a backticked string that looks like a path must exactly match a repo file — fix the typo or remove the backticks |

### 4. Write the overview

After all module pages are committed, or whenever `overview_stale` is true:

```bash
python3 "$RW" overview-prompt > "$WORK/overview-prompt.txt"
```

Follow that prompt (it embeds the fresh module summaries), save the page,
then:

```bash
python3 "$RW" commit-overview --expected-hash "<overview_hash from plan>" \
  --file "$WORK/overview.md"
```

### 5. Write the business-logic page

Whenever `business_stale` is true in the plan (or after all module pages are
committed), generate the repo-wide business-logic page. It synthesizes the
`<!--BUSINESS-->` blocks from every module page — so it must run after those
pages are committed and fresh:

```bash
python3 "$RW" business-prompt > "$WORK/business-prompt.txt"
```

Follow that prompt (it embeds the fresh per-module business summaries), save
the page, then:

```bash
python3 "$RW" commit-business --expected-hash "<overview_hash from plan>" \
  --file "$WORK/business.md"
```

### 6. Hand off

- Clean up the work directory: `rm -rf "$WORK"`.
- Offer to serve the wiki: `python3 "$RW" serve --port 8151` (run in the
  background) and give the user http://127.0.0.1:8151
- If the user wants to share the wiki or read it offline:
  `python3 "$RW" export --zip` writes a standalone single-file wiki under
  `.repowiki/` that renders from `file://` with no server.
- Explain that the post-commit hook runs model-backed generation after every
  commit and may consume quota. Install it only after explicit confirmation,
  using `python3 "$RW" hook --yes`.
- `python3 "$RW" status` shows freshness per module at any time.

## Quality bar for pages

Pages are only useful if they're specific: named functions, types, routes,
tables, and invariants — not generic prose. Show, don't tell: each section
should center on a Mermaid diagram, a verbatim code excerpt (prefixed with
its repo-relative path in backticks), or a table, with prose only to
connect them. If a module's purpose is genuinely unclear from the code, say
so on the page rather than invent a story. Every file mentioned must exist;
the viewer links backticked paths to a source browser, so a wrong path is a
broken link (and validation rejects it). The viewer also cross-links exact
module names that appear as plain text in lists and table cells — spell
related modules exactly as the plan names them, without backticks, and the
pages knit themselves together.
