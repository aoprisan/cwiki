# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`repowiki` is a single-file, zero-dependency Python CLI (stdlib + Python 3.10+ only) that generates a
private per-repo Code Wiki: one Markdown page per module, an architecture overview page, Mermaid
diagrams, and a static viewer, all under `.repowiki/` of the *target* repo. There is no test suite, no
dependency manifest, and no CI. `repowiki.py` is the entire product; `repowiki-plugin/` packages it as a
Claude Code plugin.

## Running it

```bash
python3 repowiki.py init                        # writes .repowiki/config.json
python3 repowiki.py generate --backend mock     # exercise the full pipeline with no LLM calls
python3 repowiki.py generate                    # real run (needs `claude` on PATH)
python3 repowiki.py status                      # which modules are stale (free, no LLM)
python3 repowiki.py estimate                    # token cost of the next run (free, no LLM)
python3 repowiki.py serve --port 8151
python3 repowiki.py export --zip                # standalone offline wiki, zipped
python3 repowiki.py chat "how does X work?"
```

`--repo <path>` targets a different repository; every command resolves to that repo's git root first.

`--backend mock` is the closest thing to a test harness: it substitutes `run_mock()` for the LLM and
lets you verify module grouping, hashing, state, manifest, and viewer output end to end. Run it against
a scratch repo, not this one, if you don't want `.repowiki/` written here.

## Architecture

The pipeline in `repowiki.py` is a straight line, and each stage is one function worth knowing:

1. **`list_files`** — `git ls-files` (fallback: `os.walk`), filtered by the `include`/`exclude` globs.
2. **`group_modules`** — recursive `bucket()` splits directories into modules; a directory over
   `max_module_files` is split into its subdirectories, with loose files staying at the parent level.
   Module names are directory paths (`services/billing`), or the literal `(root)`. `Module.page_id`
   slugifies the name into the `.md` filename — module name and page id are *not* interchangeable and
   the CLI's `--module` flag always wants the name.
3. **`git_hash_of`** — content hash from `git ls-files -s` blob hashes plus `git diff` (so a dirty
   working tree marks a module stale). This is the incrementality mechanism: only stale modules get
   regenerated, which is what makes the tool viable on a monorepo.
4. **`call_llm`** dispatches to one of four backends: `claude` (agentic — the prompt names the files
   and the subprocess `claude -p` explores them itself with Read/Glob/Grep, so module size barely
   matters), `claude-context` (same CLI but file contents inlined, no tool use), `api` (direct Messages
   API, needs `ANTHROPIC_API_KEY`), `mock`. Modules generate in parallel via `ThreadPoolExecutor`.
5. **Overview + business pass** — every module page embeds two machine-readable blocks:
   `<!--SUMMARY-->…<!--/SUMMARY-->` (technical) and `<!--BUSINESS-->…<!--/BUSINESS-->` (domain rules,
   inside its `## Business logic` section). `extract_summary`/`extract_business` (both over the shared
   `extract_block`) pull them into `state.json` as `summary`/`business_summary`. Those summaries are the
   sole input to `OVERVIEW_PROMPT`; the business summaries are the sole input to `BUSINESS_PROMPT`, which
   synthesizes a second top-level page (`business.md`) exactly the way the overview is built. A module
   page missing either block degrades a front page, so the prompts and `validate_page` keep demanding
   both.
6. **`write_manifest` + `write_viewer`** — `manifest.json` carries the page list *and* the full repo
   file list, which is how the viewer knows to turn a backticked path into a `/src/` source-browser
   link. `VIEWER_HTML` is a string constant rewritten on every commit; edit the constant, not the
   generated file.
7. **`export_cmd`** — reuses that same `VIEWER_HTML` for a standalone, offline, single-file wiki.

### One viewer, two data sources

`VIEWER_HTML` contains an empty `<script id="bundle" type="application/json">null</script>`. Served, the
bundle is `null` and the viewer `fetch()`es `manifest.json` and each `.md`. `export_cmd` replaces that
placeholder with `{manifest, pages}` and swaps the two cdnjs `<script src>` tags for their inlined
sources, so the result renders from `file://` with no server and no network. Exports carry no repo
sources: `manifest.files` is emptied, and `linkifyPaths` bails on an empty `fileSet` rather than emit
`/src/` links that would 404.

Three couplings will bite you. The bundle is embedded in a `type="application/json"` script, so `<` must
stay escaped as `<`. Inlined library text is escaped for `</script`. And the `<script src>` tags in
`VIEWER_HTML` must match `script_tag(url, sri)` byte for byte — `export` exits rather than silently ship
a page that still phones home. `vendor_js` verifies the cached bytes against the pinned SRI before
inlining, because those bytes end up in a file the user mails to someone.

State lives in `.repowiki/state.json`
(`modules → {hash, page_id, summary, business_summary, files, generated_at}`) and is the only thing
standing between an incremental run and a full regeneration.

### Two ways to drive generation

- **Standalone**: `generate` shells out to `claude -p` per module.
- **Plugin mode**: `plan` / `commit-page` / `overview-prompt` / `commit-overview` /
  `business-prompt` / `commit-business` exist so an *in-session* Claude Code agent is the generation
  engine instead. `plan` emits stale modules with ready-made prompts as JSON (plus `overview_stale`
  and `business_stale` flags); the agent writes each page and hands it back to `commit-page` /
  `commit-overview` / `commit-business`, which do the identical hashing/state/manifest/viewer
  bookkeeping. These commands must stay behaviorally identical to the `generate` path — the two share
  `git_hash_of`, `extract_summary`, `extract_business`, `write_manifest`, and `write_viewer` for
  exactly that reason. The business page is a second synthesized front-page-like page and must stay in
  lockstep with the overview across both paths. Never nest `claude -p` inside a Claude Code session.

The prompt constants (`MODULE_PROMPT_AGENT`, `MODULE_PROMPT_CONTEXT`, `OVERVIEW_PROMPT`,
`BUSINESS_PROMPT`, `CHAT_PROMPT`) are the real product surface. `MODULE_PROMPT_CONTEXT` is derived from
`MODULE_PROMPT_AGENT` by a literal `.replace()` on an exact substring — editing that sentence in the
agent prompt silently breaks the derivation, and `plan_cmd` also formats `MODULE_PROMPT_AGENT`
directly, so any change to its placeholders (`{name}`, `{filelist}`, `{example}`) has to hold in three
places. The module page's required H2s live in `MODULE_HEADINGS` (including `## Business logic`), the
front page's in `OVERVIEW_HEADINGS`, and the business page's in `BUSINESS_HEADINGS`; `validate_page`
enforces whichever set applies, plus the `<!--SUMMARY-->`/`<!--BUSINESS-->` blocks.

## The plugin

`repowiki-plugin/` holds the plugin source — a `plugin.json` and two skills:
- `wiki` — drives `plan` → write pages → `commit-page` → `commit-overview`, spawning parallel subagents
  for many modules.
- `wiki-context` — instructs an agent to consult an existing `.repowiki/wiki/` before grepping cold.

It deliberately does **not** contain a copy of `repowiki.py`. `./build-plugin.sh` stages the source plus
the canonical script into `dist/repowiki-plugin/` (where `skills/wiki/SKILL.md` expects it, at
`scripts/repowiki.py`) and zips it. `dist/` is gitignored, so there is exactly one copy of the script in
version control and it cannot drift from the plugin's. Run the build before `claude --plugin-dir`.
