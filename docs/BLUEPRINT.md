# Bug Museum: architecture and build blueprint

Anant Baviskar · December 2026

## Goal and scope

Bug Museum turns the bugs you have already fixed into practice exercises. It reads a repo’s Git history, rebuilds the code as it was before a fix, and uses tests to judge your new attempt.

**Version 1:** command line, Python repos using pytest, your own repos only, no AI model, fully offline.

**Not in version 1:** web or desktop UI, other languages, team features, AI hints.

## How you use it

```text
bugmuseum init <repo>     register a repo and its Python interpreter
bugmuseum scan            find and validate fix: commits
bugmuseum list            show exhibits, status and what is due
bugmuseum replay <id>     create a fresh exercise folder
bugmuseum check <id>      run the tests and record the result
bugmuseum reveal <id>     show the original fix (marks it as seen)
bugmuseum stats           attempts, passes and weak exhibits
```

## Architecture

One Python package with clear boundaries. The CLI holds no logic.

```mermaid
flowchart TD
  CLI --> Services
  Services --> Git[Git reader]
  Services --> Sandbox[Workspace builder]
  Services --> Runner[Test runner]
  Services --> Store[(SQLite)]
```

```text
bugmuseum/
  cli.py          commands and output only
  services.py     scan, replay, check, reveal
  git_reader.py   commits, changed files, snapshots
  workspace.py    build and clean exercise folders
  runner.py       run pytest with a timeout
  store.py        SQLite schema and queries
  models.py       Exhibit, Attempt, RunResult
tests/            builds small throwaway Git repos
docs/             ARCHITECTURE.md, DECISIONS.md
```

Stack: Python 3.11 or later, `argparse`, `sqlite3`, `subprocess` and pytest. The standard library keeps it small enough to rebuild by hand.

## Core flows

### Scan and validate

1. Find commits whose message starts with `fix:`. Skip merge commits and the first commit.
2. Split changed files into test files (`tests/`, `test_*.py`, `*_test.py`, `conftest.py`) and source files.
3. Require at least one of each.
4. Build the parent commit’s code plus the fix commit’s tests. These tests **must fail**.
5. Build the fix commit. The same tests **must pass**.
6. Save it as `ready` only if both hold. Otherwise save it as `rejected` with the reason.

Validation is the heart of the tool. It stops you from getting exercises that cannot be solved or are already solved.

### Replay

Export the parent commit with `git archive`, add the fix commit’s tests, then run `git init` in the new folder. The folder has no old history, so your editor cannot show the answer. Do not use `git worktree`, which shares history with the original repo.

### Check

Copy your edited source into a clean temporary folder, restore the original tests, and run them. Editing a test therefore cannot produce a false pass.

## Data model

The database lives in `~/.bugmuseum/`, outside every repo.

| Table | Main fields |
| --- | --- |
| `repos` | id, path, python\_path, added\_at |
| `exhibits` | id, repo\_id, fix\_sha, parent\_sha, title, test\_files, status, reject\_reason |
| `attempts` | id, exhibit\_id, started\_at, finished\_at, result, seen\_solution |

`repo_id` plus `fix_sha` is unique, so scanning twice adds nothing.

Review timing is simple: a failed or revealed exhibit is due in 3 days. Each unaided pass moves it to 7, 14 and then 30 days.

## Difficult cases and safety

- **Importing the wrong code:** an editable install can load your current, fixed repo. Put the exercise folder first on `PYTHONPATH` and test this case explicitly.
- **Old dependencies:** an old commit may not run with today’s packages. Reject it with the error; do not install anything automatically.
- **Test errors:** only pytest exit code 1 after successful collection counts as the expected failure. Import and setup errors mean rejected.
- **Hanging tests:** every run has a timeout, 60 seconds by default.
- **Unsafe code:** tests run with your own permissions. A temporary folder is not a sandbox, so use only repos you trust.
- **Services:** bugs needing a database or network are out of scope for version 1.

## Build plan

| Phase | Build | Done when |
| --- | --- | --- |
| 1 | Package, store, `init`, `list` | A repo can be registered and survives a restart |
| 2 | Git reader and `scan` with validation | A sample repo gives one ready and one rejected exhibit |
| 3 | `replay` and `check` | The exercise fails, then passes after a manual fix |
| 4 | `reveal`, `stats`, review dates | History and due dates are correct |
| 5 | README, Windows testing, CI | A fresh clone works by following the README |

**Later:** a Java and JUnit runner, a small web view, AI hints, and reuse inside the code-understanding trainer. Add each only after you have used version 1 on real bugs.

## Working with Antigravity

Put this blueprint in `docs/`, then give one phase at a time.

```text
Read docs/BLUEPRINT.md. Implement Phase 1 only.
Show your plan and wait for approval before coding.
Use the standard library plus pytest.
Add tests, run them and report the actual output.
Record design choices in docs/DECISIONS.md.
Stop after Phase 1.
```

After merging a phase, create a branch from the commit before it and rebuild one module by hand. Use `store.py` first, then `git_reader.py`.

## One habit it depends on

Write a test with each bug fix and commit both together, with a message starting `fix:`. Without that, the scan will find little to use.
