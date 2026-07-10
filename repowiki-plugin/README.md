# repowiki plugin for Claude Code

A local, private Code Wiki as a Claude Code plugin. Two skills plus the
bundled `repowiki.py` engine:

| Component | Invoke | What it does |
|---|---|---|
| `skills/wiki` | `/repowiki:wiki` or just ask ("document this repo", "update the wiki") | Plans stale modules, writes pages (parallel subagents on big repos), builds the overview + viewer |
| `skills/wiki-context` | automatic | When you ask "how does X work?" and a wiki exists, Claude reads the relevant wiki pages first instead of grepping cold |
| `skills/wiki/scripts/repowiki.py` | CLI | The full standalone tool: `init`, `plan`, `commit-page`, `generate`, `status`, `serve`, `chat`, `hook` |

## Why the plugin doesn't spawn `claude -p`

The standalone tool uses Claude Code headless as its generation backend.
Inside a session that would mean nested Claude processes burning tokens
twice. The plugin instead uses two plumbing commands added for exactly
this purpose:

- `repowiki plan` → JSON of stale modules, each with a ready-made page
  prompt (deterministic: grouping, hashing)
- `repowiki commit-page` / `commit-overview` → store a page, recompute the
  module hash, rebuild manifest + viewer (deterministic: bookkeeping)

The in-session agent (or its parallel subagents) does the actual reading
and writing — same division of labor as the standalone tool, minus the
extra process layer. Incremental behavior is identical: after the first
run, only modules whose content hash changed get regenerated.

## Install

This directory is the plugin *source*. It does not contain `repowiki.py` —
that lives once at the repo root and is vendored in at build time, so the
two copies can't drift. Build the assembled plugin first:

```bash
./build-plugin.sh          # → dist/repowiki-plugin/ and dist/repowiki-plugin.zip
```

**Option A — try it without installing:**

```bash
claude --plugin-dir /path/to/dist/repowiki-plugin
```

**Option B — skills-directory plugin (loads automatically, no marketplace):**

```bash
cp -r dist/repowiki-plugin ~/.claude/skills/repowiki
```

Next session it loads as `repowiki@skills-dir`. Note the scope caveat for
project-level installs: `.claude/skills/` plugins load from the directory
where you *start* Claude Code, so launch from the repo root.

**Option C — marketplace:** push `dist/repowiki-plugin` to a git repo, add a
`marketplace.json`, then `/plugin marketplace add <user>/<repo>` and
`/plugin install repowiki@<marketplace>`.

## Typical session

```
> document this codebase
  → wiki skill: init, plan (e.g. 14 stale modules), 14 parallel
    subagents write pages, commit-page × 14, overview, done.
    "Serve it? http://127.0.0.1:8151"

> how does the billing service talk to auth?
  → wiki-context skill: reads manifest + 2 pages, verifies in code,
    answers with file paths.

> I refactored services/billing, refresh the docs
  → wiki skill: plan shows exactly 1 stale module; only that page and
    the overview regenerate.
```

## Outside Claude Code

`skills/wiki/scripts/repowiki.py` is the complete standalone tool — same
file, zero dependencies. `repowiki generate` (using `claude -p` headless),
`repowiki serve`, `repowiki chat "question"`, `repowiki hook` all work
from any shell. See the header docstring for the full CLI.
