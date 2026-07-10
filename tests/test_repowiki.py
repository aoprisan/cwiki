import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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


class SemanticDiscoveryTests(unittest.TestCase):
    def write(self, root: Path, rel: str, text: str = "") -> None:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_package_manifests_define_modules_and_dependencies(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.write(root, "packages/core/package.json",
                       '{"name":"@example/core"}')
            self.write(root, "packages/core/src/index.ts", "export const x = 1")
            self.write(root, "packages/web/package.json",
                       '{"name":"@example/web","dependencies":'
                       '{"@example/core":"workspace:*"}}')
            self.write(root, "packages/web/src/index.ts",
                       'import { x } from "@example/core"')
            files = sorted(str(p.relative_to(root)) for p in root.rglob("*")
                           if p.is_file())
            modules = repowiki.discover_modules(
                root, files, dict(repowiki.DEFAULT_CONFIG))
            self.assertEqual([m.name for m in modules],
                             ["packages/core", "packages/web"])
            graph = repowiki.module_dependency_graph(root, modules)
            self.assertEqual(graph["packages/web"], ["packages/core"])
            self.assertEqual(graph["packages/core"], [])
            output = io.StringIO()
            cfg = dict(repowiki.DEFAULT_CONFIG)
            with contextlib.redirect_stdout(output):
                repowiki.plan_cmd(root, cfg, False)
            plan = json.loads(output.getvalue())
            self.assertEqual(plan["dependencies"]["packages/web"],
                             ["packages/core"])
            web = next(item for item in plan["stale"]
                       if item["module"] == "packages/web")
            self.assertIn("- packages/core", web["prompt"])

    def test_root_package_keeps_source_and_tests_together(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.write(root, "package.json", '{"name":"single-app"}')
            self.write(root, "src/app.ts")
            self.write(root, "tests/app.test.ts")
            files = ["package.json", "src/app.ts", "tests/app.test.ts"]
            modules = repowiki.discover_modules(
                root, files, dict(repowiki.DEFAULT_CONFIG))
            self.assertEqual([m.name for m in modules], ["(root)"])
            self.assertEqual(set(modules[0].files), set(files))

    def test_nested_package_manifest_owns_its_subtree(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.write(root, "apps/main/package.json", '{"name":"main"}')
            self.write(root, "apps/main/src/app.ts")
            self.write(root, "apps/main/tools/package.json", '{"name":"tools"}')
            self.write(root, "apps/main/tools/index.ts")
            files = sorted(str(p.relative_to(root)) for p in root.rglob("*")
                           if p.is_file())
            modules = repowiki.discover_modules(
                root, files, dict(repowiki.DEFAULT_CONFIG))
            by_name = {m.name: m.files for m in modules}
            self.assertEqual(set(by_name), {"apps/main", "apps/main/tools"})
            self.assertNotIn("apps/main/tools/index.ts", by_name["apps/main"])

    def test_explicit_modules_override_automatic_boundaries(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.write(root, "apps/web/package.json", '{"name":"web"}')
            self.write(root, "apps/web/src/app.ts")
            self.write(root, "libs/core/package.json", '{"name":"core"}')
            files = sorted(str(p.relative_to(root)) for p in root.rglob("*")
                           if p.is_file())
            cfg = dict(repowiki.DEFAULT_CONFIG)
            cfg["modules"] = [{"name": "frontend", "include": "apps/web/**"}]
            modules = repowiki.discover_modules(root, files, cfg)
            self.assertEqual([m.name for m in modules], ["frontend", "libs/core"])

    def test_overlapping_explicit_modules_fail_fast(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.write(root, "src/app.py")
            cfg = dict(repowiki.DEFAULT_CONFIG)
            cfg["modules"] = [
                {"name": "one", "include": "src/**"},
                {"name": "two", "include": "src/app.py"},
            ]
            with self.assertRaisesRegex(ValueError, "overlap"):
                repowiki.discover_modules(root, ["src/app.py"], cfg)

    def test_relative_import_connects_explicit_modules(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.write(root, "apps/web/index.ts",
                       'import { value } from "../../libs/core/index"')
            self.write(root, "libs/core/index.ts", "export const value = 1")
            files = ["apps/web/index.ts", "libs/core/index.ts"]
            cfg = dict(repowiki.DEFAULT_CONFIG)
            cfg["modules"] = [
                {"name": "web", "include": "apps/web/**"},
                {"name": "core", "include": "libs/core/**"},
            ]
            modules = repowiki.discover_modules(root, files, cfg)
            graph = repowiki.module_dependency_graph(root, modules)
            self.assertEqual(graph["web"], ["core"])

    def test_absolute_python_import_connects_local_module(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.write(root, "repowiki.py", "VALUE = 1")
            self.write(root, "tests/test_repowiki.py", "import repowiki")
            files = ["repowiki.py", "tests/test_repowiki.py"]
            modules = repowiki.group_modules(files, 60)
            graph = repowiki.module_dependency_graph(root, modules)
            self.assertEqual(graph["tests"], ["(root)"])

    def test_mock_generation_persists_dependency_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.write(root, "packages/core/package.json",
                       '{"name":"@example/core"}')
            self.write(root, "packages/core/index.ts", "export const x = 1")
            self.write(root, "packages/web/package.json",
                       '{"name":"@example/web","dependencies":'
                       '{"@example/core":"workspace:*"}}')
            self.write(root, "packages/web/index.ts",
                       'import { x } from "@example/core"')
            repowiki.cmd_init(root)
            cfg = repowiki.load_config(root)
            cfg["backend"] = "mock"
            repowiki.generate(root, cfg, full=False, quiet=True)
            state = repowiki.load_state(root)
            self.assertEqual(state["modules"]["packages/web"]["dependencies"],
                             ["packages/core"])
            manifest = json.loads(
                (root / ".repowiki/wiki/manifest.json").read_text())
            web = next(page for page in manifest["pages"]
                       if page["module"] == "packages/web")
            self.assertEqual(web["dependencies"], ["packages/core"])

    def test_maven_artifact_dependencies_map_to_local_module(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.write(root, "modules/core/pom.xml",
                       "<project><artifactId>core</artifactId></project>")
            self.write(root, "modules/api/pom.xml",
                       "<project><artifactId>api</artifactId><dependencies>"
                       "<dependency><artifactId>core</artifactId></dependency>"
                       "</dependencies></project>")
            files = ["modules/api/pom.xml", "modules/core/pom.xml"]
            modules = repowiki.discover_modules(
                root, files, dict(repowiki.DEFAULT_CONFIG))
            graph = repowiki.module_dependency_graph(root, modules)
            self.assertEqual(graph["modules/api"], ["modules/core"])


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
            graph = repowiki.module_dependency_graph(root, [module])
            wiki = root / ".repowiki/wiki"
            wiki.mkdir(parents=True)
            (wiki / f"{module.page_id}.md").write_text(
                valid_module_page(module.name, "app.py"))
            repowiki.save_state(root, {"modules": {module.name: {
                "page_id": module.page_id,
                "hash": repowiki.module_hash(root, module, graph[module.name]),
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
            graph = repowiki.module_dependency_graph(root, [module])
            expected = repowiki.module_hash(root, module, graph[module.name])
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

    def test_hook_is_confirmed_and_serialized(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".git/hooks").mkdir(parents=True)
            repowiki.install_hook(root, assume_yes=True)
            hook = (root / ".git/hooks/post-commit").read_text()
            self.assertIn("repowiki-generate.lock", hook)
            self.assertIn("mkdir \"$lock\"", hook)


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
