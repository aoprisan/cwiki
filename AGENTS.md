# Repository Guidelines

## Project Structure & Module Organization

The standalone CLI lives in `repowiki.py`; it contains configuration, module
discovery, generation backends, wiki serving, export, and command parsing.
`repowiki-plugin/` is the plugin source: its skills live under
`repowiki-plugin/skills/`, while the canonical CLI is copied in only during
the build. `build-plugin.sh` assembles the distributable plugin in `dist/`.
Keep generated `.repowiki/` content and `dist/` out of commits.

## Build, Test, and Development Commands

```bash
python3 repowiki.py --help       # inspect CLI commands and options
python3 repowiki.py init         # initialize wiki config in a target repo
python3 repowiki.py status       # report stale wiki modules
python3 -m unittest discover -s tests -v  # run regression tests
./build-plugin.sh                # create dist/repowiki-plugin.zip
```

The project requires Python 3.10+ and uses only the standard library; `git`
is optional but recommended. Use the `mock` backend in `.repowiki/config.json`
when exercising generation flows without Claude credentials.

## Coding Style & Naming Conventions

Follow the existing Python style: four-space indentation, standard-library
imports, type hints where they improve clarity, and compact helpers with
descriptive `snake_case` names. Use `UPPER_SNAKE_CASE` for constants and
multi-line prompt templates. Keep the CLI dependency-free and preserve the
single canonical `repowiki.py` rather than copying it into the plugin source.
Write plugin documentation as concise Markdown with clear examples.

## Testing Guidelines

Tests use Python's standard-library `unittest` framework and live under
`tests/`. Name files `test_*.py` and methods `test_*`. Before submitting, run
the full suite and exercise affected CLI flows with `backend: "mock"` for
deterministic output. For plugin changes, run `./build-plugin.sh`, validate the
assembled plugin, and verify the expected files under `dist/repowiki-plugin/`.

## Commit & Pull Request Guidelines

Use short, imperative commit subjects, as in `Build the plugin zip instead of
committing it`. Keep each commit focused. Pull requests should explain the
user-visible behavior, list validation performed, link related issues when
available, and include terminal output or screenshots for viewer/UI changes.
