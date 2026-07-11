---
name: wiki-context
description: Consult the repository's local Code Wiki before answering questions about this codebase. Use whenever the user asks how something works, where functionality lives, what the architecture is, how modules relate, or requests onboarding-style explanations — and a .repowiki/wiki/ directory exists in the repo. Checking for that directory is cheap; do it for any codebase-comprehension question before grepping the code cold.
---

# repowiki — answer from the wiki first

If `.repowiki/wiki/manifest.json` exists, the repo has a generated Code
Wiki: an `overview.md` architecture page plus one page per module, each
with a summary, key components, dependency notes, and gotchas. Reading two
wiki pages is far cheaper and faster than rediscovering module structure
by grepping, so use the wiki as your map — then verify specifics in the
actual code before asserting them.

## Procedure

1. Read `.repowiki/wiki/manifest.json`. Each page entry has `id`,
   `module`, and a one-paragraph `summary` — often enough to pick the 1–3
   relevant pages without opening them all.
2. Read `.repowiki/wiki/overview.md` for architecture-level questions;
   read `.repowiki/wiki/<page_id>.md` for module-level ones.
3. If the summaries don't identify a page — the question names a specific
   symbol, route, or table — Grep `.repowiki/wiki/*.md` for it. Pages name
   key functions and types, so a wiki grep is a handful of files instead of
   the whole repo, and the hit tells you which module owns the concept.
4. Run `python3 "${CLAUDE_PLUGIN_ROOT}/skills/wiki/scripts/repowiki.py"
   status` and check the relevant module's status.
5. Verify anything load-bearing against the source files the page cites
   (repo-relative paths in backticks). The wiki may lag the code.
6. Answer with concrete file paths, and note when the wiki and the code
   disagree.

## Staleness

`.repowiki/state.json` records a content hash per module. If the user's
question touches a module reported stale by the helper, rely on the code over
the wiki and mention that the page is out of date — offer to refresh it with
the `wiki` skill. A missing module may mean the repository layout changed;
refresh the wiki before relying on its old page.

Do not treat the wiki as authority for anything outside this repository
(external APIs, library behavior, infra); it only knows the code it was
generated from.
