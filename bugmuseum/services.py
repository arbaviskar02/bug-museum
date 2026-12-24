"""Application services for Bug Museum."""

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tempfile

from bugmuseum.git_reader import (
    ChangedFile,
    CommitInfo,
    GitError,
    get_changed_files,
    is_pytest_test_module,
    list_fix_commits,
    split_changed_files,
)
from bugmuseum.models import Exhibit, Repo, RunResult
from bugmuseum.runner import (
    DEFAULT_TEST_TIMEOUT_SECONDS,
    check_pytest_available,
    run_pytest,
)
from bugmuseum.store import RepoAlreadyExistsError, SchemaVersionError, Store
from bugmuseum.workspace import WorkspaceError, build_fix_snapshot, build_parent_snapshot

INTERPRETER_PROBE_TIMEOUT_SECONDS = 5
_INTERPRETER_PROBE_PREFIX = "BUGMUSEUM_PY:"
_INTERPRETER_PROBE_CODE = (
    f"import sys; print('{_INTERPRETER_PROBE_PREFIX}%d' % sys.version_info[0])"
)


class BugMuseumError(Exception):
    """Base error for user-facing Bug Museum failures."""


class ValidationError(BugMuseumError):
    """Raised when user-supplied paths or arguments are invalid."""


class RepoAlreadyRegisteredError(BugMuseumError):
    """Raised when initializing a repository that is already registered."""


@dataclass(frozen=True)
class InitResult:
    """Outcome of registering or updating a repository."""

    repo: Repo
    action: str  # "registered" or "updated"
    python_source: str


@dataclass(frozen=True)
class ListOverview:
    """Snapshot of registered repositories and exhibits for `bugmuseum list`."""

    repos: list[Repo]
    exhibits: list[tuple[Exhibit, str]]


@dataclass(frozen=True)
class RepoScanSummary:
    """Result summary for scanning a single registered repository."""

    repo: Repo
    ready: int = 0
    rejected: int = 0
    retried_ready: int = 0
    retried_rejected: int = 0
    skipped: int = 0
    error: str | None = None


def _normalize_repo_path(repo_path: str | Path) -> Path:
    path = Path(repo_path).expanduser().resolve()
    if not path.exists():
        raise ValidationError(f"Repository path does not exist: {path}")
    if not path.is_dir():
        raise ValidationError(f"Repository path is not a directory: {path}")
    git_marker = path / ".git"
    if not (git_marker.is_dir() or git_marker.is_file()):
        raise ValidationError(f"Not a Git repository (missing .git): {path}")
    return path


def _normalize_interpreter_path(python_path: str | Path) -> str:
    """Return an absolute interpreter path without resolving symlinks."""
    return os.path.abspath(os.path.expanduser(str(python_path)))


def _interpreter_error(python_path: str) -> str | None:
    """Return an error message if `python_path` is not a working Python 3 interpreter."""
    if not os.path.isfile(python_path):
        return f"Python interpreter not found: {python_path}"
    if os.name != "nt" and not os.access(python_path, os.X_OK):
        return f"Python interpreter is not executable: {python_path}"
    try:
        proc = subprocess.run(
            [python_path, "-c", _INTERPRETER_PROBE_CODE],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=INTERPRETER_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return (
            f"Python interpreter timed out after "
            f"{INTERPRETER_PROBE_TIMEOUT_SECONDS}s: {python_path}"
        )
    except OSError as exc:
        return f"Could not run Python interpreter ({exc}): {python_path}"

    output = proc.stdout.strip()
    if proc.returncode != 0:
        return (
            f"Python interpreter failed (exit code {proc.returncode}): {python_path}"
        )
    if not output.startswith(_INTERPRETER_PROBE_PREFIX):
        return f"Not a valid Python 3 interpreter: {python_path}"
    major = output.removeprefix(_INTERPRETER_PROBE_PREFIX)
    if major != "3":
        return f"Python 3 interpreter required (found Python {major}): {python_path}"
    return None


def _is_usable_interpreter(python_path: str) -> bool:
    return _interpreter_error(python_path) is None


def _validate_interpreter(python_path: str) -> None:
    error = _interpreter_error(python_path)
    if error is not None:
        raise ValidationError(error)


def _venv_python_path(repo_path: Path) -> Path:
    if os.name == "nt":
        return repo_path / ".venv" / "Scripts" / "python.exe"
    return repo_path / ".venv" / "bin" / "python"


def _select_default_interpreter(repo_path: Path) -> tuple[str, str]:
    venv_candidate = _normalize_interpreter_path(_venv_python_path(repo_path))
    if _is_usable_interpreter(venv_candidate):
        return venv_candidate, "repo .venv"
    return _normalize_interpreter_path(sys.executable), "current interpreter"


def _open_store(store: Store | None) -> Store:
    if store is not None:
        return store
    try:
        return Store()
    except SchemaVersionError as exc:
        raise BugMuseumError(str(exc)) from exc


def init_repo(
    repo_path: str | Path,
    python_path: str | Path | None = None,
    store: Store | None = None,
) -> InitResult:
    """Register a Git repository or update its Python interpreter when `--python` is given."""
    resolved_repo = _normalize_repo_path(repo_path)
    active_store = _open_store(store)
    existing = active_store.get_repo_by_path(str(resolved_repo))

    if existing is not None:
        if python_path is None:
            raise RepoAlreadyRegisteredError(
                f"Repository is already registered: {resolved_repo}"
            )
        chosen_python = _normalize_interpreter_path(python_path)
        _validate_interpreter(chosen_python)
        updated = active_store.update_repo_python(existing.id, chosen_python)
        return InitResult(repo=updated, action="updated", python_source="explicit")

    if python_path is not None:
        chosen_python = _normalize_interpreter_path(python_path)
        _validate_interpreter(chosen_python)
        python_source = "explicit"
    else:
        chosen_python, python_source = _select_default_interpreter(resolved_repo)

    try:
        repo = active_store.add_repo(str(resolved_repo), chosen_python)
    except RepoAlreadyExistsError as exc:
        raise RepoAlreadyRegisteredError(
            f"Repository is already registered: {resolved_repo}"
        ) from exc

    return InitResult(repo=repo, action="registered", python_source=python_source)


def list_overview(store: Store | None = None) -> ListOverview:
    """Return registered repositories and stored exhibits."""
    active_store = _open_store(store)
    return ListOverview(
        repos=active_store.list_repos(),
        exhibits=active_store.list_exhibits(),
    )


def _nearest_tests_dir(rel_path: str) -> str:
    posix = PurePosixPath(rel_path)
    for parent in posix.parents:
        if parent.name == "tests":
            return parent.as_posix()
    return posix.parent.as_posix()


def select_pytest_targets(test_changes: list[ChangedFile]) -> list[str]:
    """Select pytest targets from changed test files.

    Passes only existing `test_*.py` / `*_test.py` files when present. If only
    support files (e.g. JSON fixtures, helpers) or `conftest.py` changed, falls
    back to the nearest containing `tests` folder (or parent directory).
    """
    alive_changes = [c for c in test_changes if not c.status.startswith("D")]
    if not alive_changes:
        return []

    modules = [c.path for c in alive_changes if is_pytest_test_module(c.path)]
    if modules:
        return list(dict.fromkeys(modules))

    dirs = [_nearest_tests_dir(c.path) for c in alive_changes]
    return list(dict.fromkeys(dirs))


def _check_parent_result(res: RunResult) -> str | None:
    if res.timed_out:
        return f"parent tests timed out ({res.error})"
    if res.error:
        return f"parent test runner error: {res.error}"
    if res.leaked_imports:
        return (
            "parent tests imported from current repo instead of snapshot: "
            + ", ".join(res.leaked_imports[:3])
        )
    if res.collection_errors > 0:
        return f"parent tests had collection/import error (exit code {res.exit_code})"
    if res.setup_errors > 0:
        return f"parent tests had setup error (exit code {res.exit_code})"
    if res.teardown_errors > 0:
        return f"parent tests had teardown error (exit code {res.exit_code})"
    if res.collected == 0:
        return f"parent tests collected 0 tests (exit code {res.exit_code})"
    if res.exit_code == 0:
        return "tests already pass on parent commit"
    if res.exit_code != 1 or res.failed == 0:
        return f"parent tests did not fail cleanly (exit code {res.exit_code})"
    return None


def _check_fix_result(res: RunResult) -> str | None:
    if res.timed_out:
        return f"fix tests timed out ({res.error})"
    if res.error:
        return f"fix test runner error: {res.error}"
    if res.leaked_imports:
        return (
            "fix tests imported from current repo instead of snapshot: "
            + ", ".join(res.leaked_imports[:3])
        )
    if res.collection_errors > 0:
        return f"fix tests had collection/import error (exit code {res.exit_code})"
    if res.setup_errors > 0:
        return f"fix tests had setup error (exit code {res.exit_code})"
    if res.teardown_errors > 0:
        return f"fix tests had teardown error (exit code {res.exit_code})"
    if res.collected == 0:
        return f"fix tests collected 0 tests (exit code {res.exit_code})"
    if res.exit_code != 0 or res.failed > 0:
        return f"tests failed on fix commit (exit code {res.exit_code})"
    if res.passed == 0:
        return "no tests passed on fix commit"
    return None


def _validate_commit(
    repo: Repo,
    commit: CommitInfo,
    timeout: float,
) -> tuple[tuple[str, ...], str, str | None]:
    changes = get_changed_files(repo.path, commit.parent_sha, commit.sha)
    test_changes, source_changes = split_changed_files(changes)
    test_file_paths = tuple(c.path for c in test_changes)

    if not test_changes and not source_changes:
        return test_file_paths, "rejected", "no test files or source files changed"
    if not test_changes:
        return test_file_paths, "rejected", "no test files changed"
    if not source_changes:
        return test_file_paths, "rejected", "no source files changed"

    targets = select_pytest_targets(test_changes)
    if not targets:
        return test_file_paths, "rejected", "all changed test files were deleted"

    with tempfile.TemporaryDirectory() as work_tmp:
        parent_dir = Path(work_tmp) / "parent"
        try:
            build_parent_snapshot(
                repo.path, commit.parent_sha, commit.sha, test_changes, parent_dir
            )
        except (GitError, WorkspaceError) as exc:
            return test_file_paths, "rejected", f"failed to build parent snapshot: {exc}"

        parent_res = run_pytest(
            repo.python_path,
            parent_dir,
            targets,
            repo.path,
            timeout=timeout,
        )
        parent_error = _check_parent_result(parent_res)
        if parent_error is not None:
            return test_file_paths, "rejected", parent_error

        fix_dir = Path(work_tmp) / "fix"
        try:
            build_fix_snapshot(repo.path, commit.sha, fix_dir)
        except (GitError, WorkspaceError) as exc:
            return test_file_paths, "rejected", f"failed to build fix snapshot: {exc}"

        fix_res = run_pytest(
            repo.python_path,
            fix_dir,
            targets,
            repo.path,
            timeout=timeout,
        )
        fix_error = _check_fix_result(fix_res)
        if fix_error is not None:
            return test_file_paths, "rejected", fix_error

    return test_file_paths, "ready", None


def scan_repo(
    repo: Repo,
    store: Store,
    retry_rejected: bool = False,
    timeout: float = DEFAULT_TEST_TIMEOUT_SECONDS,
) -> RepoScanSummary:
    """Scan a single registered repository for `fix:` commits and validate them."""
    if not Path(repo.path).is_dir():
        return RepoScanSummary(repo=repo, error=f"Repository not found: {repo.path}")

    pytest_error = check_pytest_available(repo.python_path)
    if pytest_error is not None:
        return RepoScanSummary(repo=repo, error=pytest_error)

    try:
        commits = list_fix_commits(repo.path)
    except GitError as exc:
        return RepoScanSummary(repo=repo, error=str(exc))

    ready = 0
    rejected = 0
    retried_ready = 0
    retried_rejected = 0
    skipped = 0

    for commit in commits:
        existing = store.get_exhibit_by_sha(repo.id, commit.sha)
        if existing is not None:
            if existing.status == "ready" or not retry_rejected:
                skipped += 1
                continue

        try:
            test_files, status, reject_reason = _validate_commit(repo, commit, timeout)
        except GitError as exc:
            return RepoScanSummary(
                repo=repo,
                ready=ready,
                rejected=rejected,
                retried_ready=retried_ready,
                retried_rejected=retried_rejected,
                skipped=skipped,
                error=str(exc),
            )

        if existing is not None:
            store.update_rejected_exhibit(
                existing.id,
                parent_sha=commit.parent_sha,
                title=commit.title,
                test_files=test_files,
                status=status,
                reject_reason=reject_reason,
            )
            if status == "ready":
                retried_ready += 1
            else:
                retried_rejected += 1
        else:
            store.add_exhibit(
                repo_id=repo.id,
                fix_sha=commit.sha,
                parent_sha=commit.parent_sha,
                title=commit.title,
                test_files=test_files,
                status=status,
                reject_reason=reject_reason,
            )
            if status == "ready":
                ready += 1
            else:
                rejected += 1

    return RepoScanSummary(
        repo=repo,
        ready=ready,
        rejected=rejected,
        retried_ready=retried_ready,
        retried_rejected=retried_rejected,
        skipped=skipped,
    )


def scan_all(
    store: Store | None = None,
    retry_rejected: bool = False,
    timeout: float = DEFAULT_TEST_TIMEOUT_SECONDS,
) -> list[RepoScanSummary]:
    """Scan all registered repositories for `fix:` commits."""
    active_store = _open_store(store)
    return [
        scan_repo(repo, active_store, retry_rejected=retry_rejected, timeout=timeout)
        for repo in active_store.list_repos()
    ]
