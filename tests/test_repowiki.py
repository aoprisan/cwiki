import contextlib
import io
import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import repowiki


def valid_module_page(module: str, path: str) -> str:
    return f"""# {module}

<!--SUMMARY-->A substantive module summary used to verify deterministic page validation.<!--/SUMMARY-->

## Architecture

```mermaid
flowchart LR
  A[Input] --> B[Output]
```

## Key flows

`{path}`

## Key components

| File or Symbol | Role |
|---|---|
| `{path}` | Core file |

## Infrastructure & dependencies

None.

## Gotchas & invariants

Keep the test deterministic.
"""


class FileDiscoveryTests(unittest.TestCase):
    def test_exclude_globs_match_directories_at_any_depth(self):
        self.assertTrue(repowiki.glob_match(
            "node_modules/lodash/index.js", "node_modules/*"))
        self.assertTrue(repowiki.glob_match(
            "packages/app/node_modules/lodash/index.js", "node_modules/*"))
        self.assertTrue(repowiki.glob_match(
            "services/api/dist/bundle.js", "dist/*"))
        self.assertTrue(repowiki.glob_match(
            "packages/app/.claude/settings.json", ".claude/*"))
        self.assertFalse(repowiki.glob_match("src/main.py", "dist/*"))
        self.assertFalse(repowiki.glob_match(
            "src/distributed/main.py", "dist/*"))

    def test_basename_globs_still_match(self):
        self.assertTrue(repowiki.glob_match("deep/dir/Cargo.lock", "*.lock"))
        self.assertFalse(repowiki.glob_match("deep/dir/main.rs", "*.lock"))


class ModuleGroupingTests(unittest.TestCase):
    def test_small_repo_keeps_top_level_packages_distinct(self):
        modules = repowiki.group_modules(
            ["README.md", "src/app.py", "tests/test_app.py"], 60)
        self.assertEqual([m.name for m in modules], ["(root)", "src", "tests"])

    def test_flat_directories_are_chunked(self):
        modules = repowiki.group_modules([f"file{i}.py" for i in range(5)], 2)
        self.assertEqual([len(m.files) for m in modules], [2, 2, 1])

    def test_sanitized_page_id_collisions_are_disambiguated(self):
        modules = repowiki.group_modules(["a-b/x.py", "a.b/y.py"], 60)
        self.assertEqual(len({m.page_id for m in modules}), 2)


class WorkflowTests(unittest.TestCase):
    def test_init_creates_gitignore(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repowiki.cmd_init(root)
            self.assertEqual((root / ".gitignore").read_text(), ".repowiki/\n")

    def test_plan_reports_removed_modules_and_missing_overview(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("print('ok')\n")
            repowiki.cmd_init(root)
            repowiki.save_state(root, {"modules": {
                "deleted": {"page_id": "deleted", "hash": "old"}
            }})
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                repowiki.plan_cmd(root, repowiki.load_config(root), False)
            plan = json.loads(output.getvalue())
            self.assertEqual(plan["removed"], ["deleted"])
            self.assertTrue(plan["overview_stale"])
            self.assertIn("overview_hash", plan)
            self.assertIn("hash", plan["stale"][0])

    def test_plan_marks_missing_overview_when_modules_are_fresh(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("print('ok')\n")
            repowiki.cmd_init(root)
            cfg = repowiki.load_config(root)
            module = repowiki.current_modules(root, cfg)[0]
            wiki = root / ".repowiki/wiki"
            wiki.mkdir(parents=True)
            (wiki / f"{module.page_id}.md").write_text(
                valid_module_page(module.name, "app.py"))
            repowiki.save_state(root, {"modules": {module.name: {
                "page_id": module.page_id,
                "hash": repowiki.git_hash_of(root, module.files),
            }}})
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                repowiki.plan_cmd(root, cfg, False)
            plan = json.loads(output.getvalue())
            self.assertEqual(plan["stale"], [])
            self.assertTrue(plan["overview_stale"])

    def test_commit_rejects_source_drift(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "app.py"
            source.write_text("print('before')\n")
            repowiki.cmd_init(root)
            cfg = repowiki.load_config(root)
            module = repowiki.current_modules(root, cfg)[0]
            expected = repowiki.git_hash_of(root, module.files)
            source.write_text("print('after')\n")
            with self.assertRaises(SystemExit) as raised:
                repowiki.commit_page(
                    root, cfg, module.name,
                    valid_module_page(module.name, "app.py"), expected)
            self.assertIn("changed after planning", str(raised.exception))

    def test_invalid_page_is_not_committed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("print('ok')\n")
            repowiki.cmd_init(root)
            cfg = repowiki.load_config(root)
            module = repowiki.current_modules(root, cfg)[0]
            with self.assertRaises(SystemExit) as raised:
                repowiki.commit_page(root, cfg, module.name, "# incomplete")
            self.assertIn("invalid page", str(raised.exception))

    def test_mock_generation_passes_validation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "README.md").write_text("# Example\n")
            repowiki.cmd_init(root)
            cfg = repowiki.load_config(root)
            cfg["backend"] = "mock"
            repowiki.generate(root, cfg, full=False, quiet=True)
            self.assertTrue((root / ".repowiki/wiki/overview.md").exists())

    def test_module_removal_regenerates_overview(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("print('ok')\n")
            (root / "lib").mkdir()
            (root / "lib/util.py").write_text("x = 1\n")
            repowiki.cmd_init(root)
            cfg = repowiki.load_config(root)
            cfg["backend"] = "mock"
            repowiki.generate(root, cfg, full=False, quiet=True)
            state = repowiki.load_state(root)
            self.assertIn("lib", state["modules"])
            lib_page = root / ".repowiki/wiki" / (
                state["modules"]["lib"]["page_id"] + ".md")
            self.assertTrue(lib_page.exists())

            (root / "lib/util.py").unlink()
            (root / "lib").rmdir()
            calls = []
            real = repowiki.call_llm

            def counting(prompt, cfg2, cwd):
                calls.append(prompt)
                return real(prompt, cfg2, cwd)

            with mock.patch.object(repowiki, "call_llm", counting):
                repowiki.generate(root, cfg, full=False, quiet=True)
            self.assertEqual(len(calls), 1)
            self.assertIn("(overview)", calls[0])
            self.assertNotIn("lib", repowiki.load_state(root)["modules"])
            self.assertFalse(lib_page.exists())

    def test_hook_is_confirmed_and_serialized(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".git/hooks").mkdir(parents=True)
            repowiki.install_hook(root, assume_yes=True)
            hook = (root / ".git/hooks/post-commit").read_text()
            self.assertIn("repowiki-generate.lock", hook)
            self.assertIn("mkdir \"$lock\"", hook)


class EstimateTests(unittest.TestCase):
    def test_approx_tokens_rounds_up(self):
        self.assertEqual(repowiki.approx_tokens(0), 0)
        self.assertEqual(repowiki.approx_tokens(1), 1)
        self.assertEqual(repowiki.approx_tokens(4), 1)
        self.assertEqual(repowiki.approx_tokens(5), 2)

    def test_agentic_estimate_charges_source_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("print('ok')\n" * 500)
            repowiki.cmd_init(root)
            cfg = repowiki.load_config(root)
            module = repowiki.current_modules(root, cfg)[0]
            agentic = repowiki.estimate_module_tokens(
                root, module, cfg, agentic=True)
            prompt_only = repowiki.approx_tokens(len(
                repowiki.build_module_prompt(
                    root, module, dict(cfg, backend="claude")).encode()))
            source = repowiki.approx_tokens(
                repowiki.module_source_bytes(root, module))
            self.assertGreaterEqual(agentic["input"], source)
            self.assertGreater(agentic["input"], prompt_only)
            self.assertEqual(agentic["output"], repowiki.PAGE_OUTPUT_TOKENS)

    def test_estimate_json_totals_add_up(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("print('ok')\n")
            repowiki.cmd_init(root)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                repowiki.estimate_cmd(root, repowiki.load_config(root),
                                      full=False, as_json=True)
            est = json.loads(output.getvalue())
            self.assertTrue(est["stale"])
            self.assertIsNotNone(est["overview"])
            self.assertEqual(
                est["estimated_input_tokens"],
                sum(e["input"] for e in est["stale"]) + est["overview"]["input"])
            self.assertEqual(
                est["estimated_total_tokens"],
                est["estimated_input_tokens"] + est["estimated_output_tokens"])
            self.assertGreater(est["estimated_total_tokens"], 0)

    def test_estimate_is_zero_when_wiki_is_fresh(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("print('ok')\n")
            repowiki.cmd_init(root)
            cfg = repowiki.load_config(root)
            module = repowiki.current_modules(root, cfg)[0]
            wiki = root / ".repowiki/wiki"
            wiki.mkdir(parents=True)
            (wiki / f"{module.page_id}.md").write_text(
                valid_module_page(module.name, "app.py"))
            (wiki / "overview.md").write_text("# overview\n")
            repowiki.save_state(root, {"modules": {module.name: {
                "page_id": module.page_id,
                "hash": repowiki.git_hash_of(root, module.files),
            }}})
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                repowiki.estimate_cmd(root, cfg, full=False, as_json=True)
            est = json.loads(output.getvalue())
            self.assertEqual(est["stale"], [])
            self.assertIsNone(est["overview"])
            self.assertEqual(est["estimated_total_tokens"], 0)

    def test_plan_carries_token_estimates(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("print('ok')\n")
            repowiki.cmd_init(root)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                repowiki.plan_cmd(root, repowiki.load_config(root), False)
            plan = json.loads(output.getvalue())
            per_module = plan["stale"][0]["estimated_tokens"]
            self.assertGreater(per_module["input"], 0)
            self.assertEqual(per_module["output"], repowiki.PAGE_OUTPUT_TOKENS)
            self.assertGreaterEqual(
                plan["estimated_total_tokens"],
                per_module["input"] + per_module["output"])


class PromptTests(unittest.TestCase):
    """The prompt constants are the product surface; these tests guard the
    couplings that editing them can silently break (see CLAUDE.md)."""

    def test_context_prompt_derivation_still_applies(self):
        # MODULE_PROMPT_CONTEXT is derived from MODULE_PROMPT_AGENT by a
        # literal .replace(); if the target sentence is reworded the replace
        # becomes a no-op and the context backend tells the model to use
        # tools it doesn't have.
        self.assertNotIn("Read/Glob/Grep", repowiki.MODULE_PROMPT_CONTEXT)
        self.assertIn("inlined below", repowiki.MODULE_PROMPT_CONTEXT)
        self.assertIn("{contents}", repowiki.MODULE_PROMPT_CONTEXT)

    def test_prompts_format_cleanly(self):
        # A stray literal brace anywhere in the templates breaks .format()
        # at generation time; plan_cmd also formats MODULE_PROMPT_AGENT.
        page = repowiki.MODULE_PROMPT_AGENT.format(
            name="mod", filelist="- a.py", example="a.py")
        self.assertIn("MODULE: mod", page)
        repowiki.MODULE_PROMPT_CONTEXT.format(
            name="mod", filelist="- a.py", example="a.py", contents="x")
        repowiki.OVERVIEW_PROMPT.format(repo="r", summaries="- **m**: s")
        repowiki.CHAT_PROMPT.format(repo="r", question="q", pages="p")

    def test_prompts_demand_what_validation_rejects(self):
        for heading in repowiki.MODULE_HEADINGS:
            self.assertIn(heading, repowiki.MODULE_PROMPT_AGENT)
        for heading in repowiki.OVERVIEW_HEADINGS:
            self.assertIn(heading, repowiki.OVERVIEW_PROMPT)
        for prompt in (repowiki.MODULE_PROMPT_AGENT, repowiki.OVERVIEW_PROMPT):
            self.assertIn("<!--SUMMARY-->", prompt)
            self.assertIn("<!--/SUMMARY-->", prompt)
            self.assertIn("```mermaid```", prompt)


class ViewerSecurityTests(unittest.TestCase):
    def test_source_target_is_manifest_limited_and_contained(self):
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td)
            root = parent / "repo"
            sibling = parent / "repo-secret"
            root.mkdir()
            sibling.mkdir()
            (root / "safe.py").write_text("safe\n")
            (sibling / "secret.txt").write_text("secret\n")
            self.assertEqual(
                repowiki.safe_source_target(root, "safe.py", {"safe.py"}),
                (root / "safe.py").resolve())
            self.assertIsNone(repowiki.safe_source_target(
                root, "../repo-secret/secret.txt", {"../repo-secret/secret.txt"}))
            self.assertIsNone(repowiki.safe_source_target(root, "safe.py", set()))

    def test_viewer_sanitizes_markdown_and_searches_page_text(self):
        self.assertIn("DOMPurify.sanitize(rendered", repowiki.VIEWER_HTML)
        self.assertIn("getSearchIndex", repowiki.VIEWER_HTML)
        self.assertIn("securityLevel:\"strict\"", repowiki.VIEWER_HTML)

    def test_export_inlines_all_pinned_browser_libraries(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wiki = root / ".repowiki/wiki"
            wiki.mkdir(parents=True)
            manifest = {"repo": "example", "files": [], "pages": [
                {"id": "overview", "module": "(overview)", "summary": ""}
            ]}
            (wiki / "manifest.json").write_text(json.dumps(manifest))
            (wiki / "overview.md").write_text("# Example\n")
            with mock.patch.object(repowiki, "vendor_js",
                                   return_value="window.vendor=true;"):
                doc, _ = repowiki.export_html(root)
            for url, sri in repowiki.VENDOR_JS.values():
                self.assertNotIn(repowiki.script_tag(url, sri), doc)
            self.assertEqual(doc.count("window.vendor=true;"), 3)


if __name__ == "__main__":
    unittest.main()
