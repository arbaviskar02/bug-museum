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
