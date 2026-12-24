# Design Decisions

This document records design choices made while building Bug Museum.

## Phase 1: Package, store, `init`, `list`

### 1. Database location and `BUGMUSEUM_HOME` override
- **Choice:** Default to `~/.bugmuseum/bugmuseum.db`, computed dynamically via `Path.home()`. Honor `BUGMUSEUM_HOME` when set and non-empty.
- **Why:** Matches the blueprint requirement to keep the database outside every repository while letting tests and local experiments run in complete isolation without touching the user's real `~/.bugmuseum/`.

### 2. Explicit SQLite connection closing
- **Choice:** `Store._connect()` opens a short-lived connection per operation, sets `PRAGMA foreign_keys = ON`, commits or rolls back via `with conn:`, and always calls `conn.close()` in a `finally` block.
- **Why:** Python's `sqlite3.Connection.__exit__` commits or rolls back transactions but does not close the connection. Closing explicitly on every call avoids locked database files in Windows tests and processes.

### 3. Schema versioning with `PRAGMA user_version = 1`
- **Choice:** Record schema version `1` via SQLite's built-in `PRAGMA user_version` when initializing an empty database (`user_version == 0`). Refuse to operate on databases with a higher `user_version`.
- **Why:** Gives later phases a simple, standard-library migration hook without adding a separate metadata table.

### 4. All three tables created up front; `test_files` stored as JSON
- **Choice:** Create `repos`, `exhibits`, and `attempts` in schema version `1` with `UNIQUE (repo_id, fix_sha)` on `exhibits` and `ON DELETE CASCADE` foreign keys. Store `exhibits.test_files` as a JSON array string and decode to `tuple[str, ...]`.
- **Why:** Matches the blueprint data model from day one so Phase 2–4 work builds on a stable schema. JSON avoids delimiter bugs with spaces or unusual filenames.

### 5. Duplicate `init` behavior
- **Choice:**
  - `bugmuseum init <repo>` on an already-registered path prints an error containing `already registered` and exits non-zero.
  - `bugmuseum init <repo> --python <path>` validates the new interpreter first, then runs `UPDATE repos SET python_path = ? WHERE id = ?` in place.
- **Why:** Protects against accidental duplicate registrations while giving a safe way to change a repository's interpreter without deleting and recreating its row (which would change its `id` and cascade-delete exhibits and attempts).

### 6. Default Python interpreter detection, validation, and symlink preservation
- **Choice:** When `--python` is omitted on a new registration, prefer the target repo's `.venv` (`.venv/Scripts/python.exe` on Windows, `.venv/bin/python` on POSIX) if present and usable, otherwise fall back to `sys.executable`. Validate both explicit (`--python`) and `.venv` candidate interpreters by running them with `stdin=subprocess.DEVNULL` and a 5-second timeout, checking exit code `0` and a `BUGMUSEUM_PY:3` sentinel on stdout (using `%`-formatting so Python 2 reports its major version cleanly). Report which source was chosen in the CLI output. Normalize interpreter paths with `os.path.abspath(os.path.expanduser(...))` rather than `Path.resolve()`.
- **Why:** File existence alone accepts empty files on Windows (where `os.X_OK` does not enforce executability), non-Python scripts, or Python 2. Running the candidate catches broken/wrong interpreters early while leaving symlinks unresolved so venv interpreters keep reading their `pyvenv.cfg`. Target repository paths are still resolved with `Path.resolve()` so equivalent paths map to a single `repos.path` row.

### 7. Accepting `.git` as either a directory or a file
- **Choice:** Treat a directory as a Git repository when `<repo>/.git` is either a directory or a file.
- **Why:** Regular clones store `.git` as a directory, whereas Git worktrees and submodules use a `.git` file pointing to the gitdir. Supporting both avoids shelling out to `git` before Phase 2 introduces `git_reader.py`.

### 8. `list` output in Phase 1
- **Choice:** Show both registered repositories and stored exhibits (with `-` as the `DUE` placeholder until Phase 4 adds review scheduling).
- **Why:** Phase 1 does not include `scan`, so showing registered repositories makes registration and persistence across restarts immediately observable from the CLI without inventing an extra command outside the blueprint.

### 9. Flat package layout and Phase 1 boundaries
- **Choice:** Declare `packages = ["bugmuseum"]` explicitly in `pyproject.toml` and include `bugmuseum/__main__.py`. Defer `git_reader.py`, `workspace.py`, `runner.py`, `RunResult`, `docs/ARCHITECTURE.md`, and review-date calculation to Phases 2–4.
- **Why:** Explicit package listing avoids setuptools flat-layout discovery conflicts with `docs/` and `tests/`. Keeping unused modules out of Phase 1 matches the blueprint's incremental build plan.

### 10. Timestamps
- **Choice:** Store timestamps as UTC ISO-8601 strings with second precision (`YYYY-MM-DDTHH:MM:SS+00:00`).
- **Why:** Standard library only, unambiguous across timezones, and easy to parse and compare in later phases.

## Phase 2: Git reader and `scan` with validation

### 11. Diffing with `-z` and `--no-renames`
- **Choice:** Use `git diff --name-status --no-renames -z <parent_sha> <fix_sha>` and raw bytes from `git show <sha>:<path>`.
- **Why:** `-z` disables path quoting and handles spaces and Unicode reliably on Ubuntu and Windows. `--no-renames` represents renames and moves as a delete plus an add, making test-file overlay deterministic. Reading blobs as raw bytes avoids encoding/CRLF corruption.

### 12. Snapshot isolation and leaked-import detection
- **Choice:** Run pytest with `cwd=snapshot_dir`, put `snapshot_dir/src` (if present) and `snapshot_dir` first on `PYTHONPATH` (stripping live repo entries while preserving `.venv` site-packages), filter live repo paths from `sys.path` inside a small runner bootstrap passed via a JSON config file, and inspect `sys.modules` afterward for any imported module whose `__file__` resolves inside the live repo (outside `sys.prefix` / `sys.exec_prefix` / `sys.base_prefix` / `site-packages`).
- **Why:** Guards against `.pth` editable installs, `src/`-layout fallthrough, and PEP 660 `MetaPathFinder` editable hooks on both Linux and Windows. Passing paths via JSON avoids escaping issues with backslashes, spaces, and quotes.

### 13. Distinguishing real test failures from import/collection/setup errors
- **Choice:** Pass an inline pytest plugin to `pytest.main(..., plugins=[collector])` and write a JSON report to a temporary file outside the snapshot. Parent validation requires `exit_code == 1`, `collected > 0`, zero collection/setup/teardown errors, `failed > 0`, and no leaked imports. Fix validation requires `exit_code == 0`, `collected > 0`, zero collection/setup/teardown errors, `failed == 0`, `passed > 0`, and no leaked imports.
- **Why:** Pytest returns exit code `1` for fixture setup and teardown errors as well as assertion failures. Tracking report phases directly catches setup/teardown/collection errors without third-party plugins and keeps test stdout from corrupting the result.

### 14. Selecting pytest targets vs overlaying test files
- **Choice:** Overlay all changed test/support files (`tests/`, `test_*.py`, `*_test.py`, `conftest.py`) onto the parent snapshot (removing deleted ones). Pass only existing changed `test_*.py` / `*_test.py` files to pytest; if only support files (such as JSON fixtures or helpers) or `conftest.py` changed, pass the nearest containing `tests` folder (or parent directory when outside `tests/`).
- **Why:** Avoids passing non-test support files (like JSON fixtures or helpers) as pytest arguments while still ensuring fixture/helper changes are overlaid and exercised against the right test folder.

### 15. Saving missing-test/source `fix:` commits as `rejected`
- **Choice:** Record `fix:` commits missing test files or source files as `rejected` with an explicit `reject_reason`.
- **Why:** Matches the blueprint validation flow, keeps scanning idempotent, and explains why a `fix:` commit did not become a `ready` exhibit.

### 16. Handling a target interpreter without pytest
- **Choice:** Probe `import pytest` once per repo at the start of `scan`. Never install pytest automatically and do not record commits as `rejected` when pytest is missing; print an actionable error, continue scanning other repos, and exit non-zero.
- **Why:** Missing pytest is a repo environment issue, not a bad commit. Recording commits as `rejected` would block them via `UNIQUE (repo_id, fix_sha)` even after pytest is installed.

### 17. `scan --retry-rejected`
- **Choice:** Keep `bugmuseum scan` taking no repo argument, and add `--retry-rejected` to revalidate existing `rejected` rows in place (`WHERE id = ? AND status = 'rejected'`). Never modify `ready` rows or `attempts`.
- **Why:** Lets users recheck commits after fixing their environment (e.g. installing a missing dependency) while preserving exhibit IDs and existing history.

## Phase 3: `replay` and `check`

### 18. Replay folder layout (`exhibit-<id>/run-<n>`) and no trace of the fix
- **Choice:** Store each replay under `<bugmuseum_home>/workspaces/exhibit-<id>/run-<n>`, built in a sibling staging directory via `git archive <parent_sha>` plus test/support overlay from `<fix_sha>`, initialized with a fresh `git init` and a single generic baseline commit (`exercise baseline`, no remotes, no original author/title/SHA), then moved atomically into place. Keep `.runs.json` (mapping run number to its starting `attempt.id`) in `exhibit-<id>/`, outside `run-<n>/`.
- **Why:** Keeps exercises isolated from the original repository with zero old history and zero Bug Museum metadata inside the exercise folder, while supporting a clean local `git diff` and atomic creation on failure.

### 19. No overwriting old runs; new run only after a pass
- **Choice:** Refuse `bugmuseum replay <id>` (printing the existing path and exiting non-zero) whenever the latest `run-<n>` has not yet recorded a `pass` attempt. Once the latest run has a recorded `pass`, `replay` creates `run-<n+1>` without overwriting or deleting earlier runs.
- **Why:** Protects in-progress work from accidental loss while letting learners re-practice a solved exhibit cleanly.

### 20. `check` sandbox restoration and `.venv` / `venv` exclusion
- **Choice:** Always check the latest `run-<n>` by copying its contents into a clean temporary sandbox (excluding `.git`, `.venv`, `venv`, `__pycache__`, `.pytest_cache`, and `*.pyc`/`*.pyo`), deleting every sandbox file matching `is_test_file` (also pruning `.venv`, `venv`, `.git`, `__pycache__`, `.pytest_cache`), and copying back every test/support file from a canonical `parent_sha` + `fix_sha` test snapshot. Leave the replay folder untouched.
- **Why:** Prevents test tampering from producing false passes while preserving modified, newly added (untracked), and deleted source files. Excluding `.venv` and `venv` from both copying and deletion avoids touching installed packages and keeps sandboxes fast and safe on Windows.

### 21. Attempt lifecycle and repeated checks after a pass
- **Choice:** `replay <id>` creates an open `attempts` row (`finished_at=NULL`, `result=NULL`). `check <id>` completes that open row on its first check and inserts a new completed row on later checks until the current run records a `pass`. Once a run has a recorded `pass` (tracked from its starting `attempt.id` via SQLite `attempts` + `.runs.json`), later `check` calls still execute and print the result but add no attempt rows. No schema change is needed (`PRAGMA user_version` stays `1`).
- **Why:** Preserves clean `started_at`/`finished_at` history per run without polluting stats with post-pass re-checks, and keeps SQLite `attempts` as the single source of truth for pass state.

### 22. Distinct `attempts.result` labels
- **Choice:** Record `pass`, `fail`, `setup_error`, `collection_error`, `teardown_error`, `timeout`, and `error` distinctly in `attempts.result`. Return CLI exit code `0` for `pass` and `1` otherwise.
- **Why:** Separates real test failures from fixture setup errors (which also exit `1` in pytest), import/syntax errors, and timeouts so Phase 4 stats and review scheduling remain accurate.
