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
from bugmuseum.models import Attempt, Exhibit, Repo, RunResult
from bugmuseum.runner import (
    DEFAULT_TEST_TIMEOUT_SECONDS,
    check_pytest_available,
    run_pytest,
)
from bugmuseum.store import (
    RepoAlreadyExistsError,
    SchemaVersionError,
    Store,
    utc_now_iso,
)
from bugmuseum.workspace import (
    CheckSandboxResult,
    RunInfo,
    WorkspaceError,
    build_check_sandbox,
    build_fix_snapshot,
    build_parent_snapshot,
    create_replay_workspace,
    exhibit_workspace_root,
    get_latest_run,
    record_run_start_attempt,
)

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


class WorkspaceAlreadyExistsError(BugMuseumError):
    """Raised when replaying an exhibit whose latest run has not passed yet."""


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


@dataclass(frozen=True)
class ReplayResult:
    """Outcome of creating a fresh replay run workspace."""

    exhibit: Exhibit
    run_number: int
    workspace_path: Path
    attempt: Attempt


@dataclass(frozen=True)
class CheckResult:
    """Outcome of checking the latest replay run against canonical tests."""

    exhibit: Exhibit
    run: RunInfo
    result: str
    detail: str | None
    run_result: RunResult
    sandbox: CheckSandboxResult
    attempt: Attempt | None
    already_passed: bool
    attempt_recorded: bool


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


def classify_check_result(res: RunResult) -> tuple[str, str | None]:
    """Classify a check `RunResult` into a distinct `attempts.result` label and detail."""
    if res.timed_out:
        return "timeout", f"tests timed out ({res.error})"
    if res.error:
        return "error", f"test runner error: {res.error}"
    if res.leaked_imports:
        return (
            "error",
            "tests imported from current repo instead of snapshot: "
            + ", ".join(res.leaked_imports[:3]),
        )
    if res.collection_errors > 0:
        return "collection_error", f"collection/import error (exit code {res.exit_code})"
    if res.setup_errors > 0:
        return "setup_error", f"fixture setup error (exit code {res.exit_code})"
    if res.teardown_errors > 0:
        return "teardown_error", f"fixture teardown error (exit code {res.exit_code})"
    if res.collected == 0:
        return "error", f"collected 0 tests (exit code {res.exit_code})"
    if res.exit_code == 0 and res.failed == 0 and res.passed > 0:
        return "pass", None
    if res.exit_code == 1 and res.failed > 0:
        return "fail", f"{res.failed} test(s) failed"
    if res.exit_code == 0 and res.passed == 0:
        return "error", "no tests passed on check run"
    return "error", f"unexpected test exit code {res.exit_code}"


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


def _load_ready_exhibit_and_repo(store: Store, exhibit_id: int) -> tuple[Exhibit, Repo]:
    exhibit = store.get_exhibit_by_id(exhibit_id)
    if exhibit is None:
        raise ValidationError(f"Exhibit #{exhibit_id} not found.")
    if exhibit.status != "ready":
        reason = f" ({exhibit.reject_reason})" if exhibit.reject_reason else ""
        raise ValidationError(
            f"Exhibit #{exhibit_id} is not ready (status: {exhibit.status}{reason})."
        )
    repo = store.get_repo_by_id(exhibit.repo_id)
    if repo is None:
        raise ValidationError(
            f"Repository #{exhibit.repo_id} for exhibit #{exhibit_id} not found."
        )
    if not Path(repo.path).is_dir():
        raise ValidationError(f"Repository path not found: {repo.path}")
    return exhibit, repo


def _run_has_passed(store: Store, exhibit_id: int, run: RunInfo) -> bool:
    if run.start_attempt_id is None:
        return False
    return store.has_passed_attempt(exhibit_id, min_attempt_id=run.start_attempt_id)


def replay_exhibit(
    exhibit_id: int,
    store: Store | None = None,
) -> ReplayResult:
    """Create `exhibit-<id>/run-<n>` if no run exists or the latest run has passed."""
    active_store = _open_store(store)
    exhibit, repo = _load_ready_exhibit_and_repo(active_store, exhibit_id)

    exhibit_root = exhibit_workspace_root(active_store.db_path, exhibit.id)
    latest_run = get_latest_run(exhibit_root)
    if latest_run is not None:
        if not _run_has_passed(active_store, exhibit.id, latest_run):
            raise WorkspaceAlreadyExistsError(
                f"Latest replay run for exhibit #{exhibit.id} has not passed yet: "
                f"{latest_run.path}. Refusing to overwrite or start a new run."
            )
        next_run_number = latest_run.number + 1
    else:
        next_run_number = 1

    try:
        changes = get_changed_files(repo.path, exhibit.parent_sha, exhibit.fix_sha)
        test_changes, _ = split_changed_files(changes)
        workspace_dir = create_replay_workspace(
            repo.path,
            exhibit.parent_sha,
            exhibit.fix_sha,
            test_changes,
            exhibit_root,
            next_run_number,
        )
    except (GitError, WorkspaceError) as exc:
        raise BugMuseumError(str(exc)) from exc

    attempt = active_store.start_attempt(exhibit.id)
    record_run_start_attempt(exhibit_root, next_run_number, attempt.id)
    return ReplayResult(
        exhibit=exhibit,
        run_number=next_run_number,
        workspace_path=workspace_dir,
        attempt=attempt,
    )


def check_exhibit(
    exhibit_id: int,
    store: Store | None = None,
    timeout: float = DEFAULT_TEST_TIMEOUT_SECONDS,
) -> CheckResult:
    """Check the latest replay run in a clean sandbox with canonical tests restored."""
    active_store = _open_store(store)
    exhibit, repo = _load_ready_exhibit_and_repo(active_store, exhibit_id)

    exhibit_root = exhibit_workspace_root(active_store.db_path, exhibit.id)
    latest_run = get_latest_run(exhibit_root)
    if latest_run is None:
        raise ValidationError(
            f"No replay workspace found for exhibit #{exhibit.id}. "
            f"Run 'bugmuseum replay {exhibit.id}' first."
        )

    pytest_error = check_pytest_available(repo.python_path)
    if pytest_error is not None:
        raise BugMuseumError(pytest_error)

    try:
        changes = get_changed_files(repo.path, exhibit.parent_sha, exhibit.fix_sha)
        test_changes, _ = split_changed_files(changes)
    except GitError as exc:
        raise BugMuseumError(str(exc)) from exc

    targets = select_pytest_targets(test_changes)
    if not targets:
        raise ValidationError(f"No runnable test targets found for exhibit #{exhibit.id}.")

    already_passed = _run_has_passed(active_store, exhibit.id, latest_run)
    started_at = utc_now_iso()

    with tempfile.TemporaryDirectory() as check_tmp:
        check_dir = Path(check_tmp) / "sandbox"
        try:
            sandbox = build_check_sandbox(
                latest_run.path,
                repo.path,
                exhibit.parent_sha,
                exhibit.fix_sha,
                test_changes,
                check_dir,
            )
        except (GitError, WorkspaceError, OSError) as exc:
            raise BugMuseumError(f"Failed to prepare check sandbox: {exc}") from exc

        run_result = run_pytest(
            repo.python_path,
            check_dir,
            targets,
            repo.path,
            timeout=timeout,
        )

    finished_at = utc_now_iso()
    result_code, detail = classify_check_result(run_result)

    if already_passed:
        attempt = None
        attempt_recorded = False
    else:
        attempt = active_store.complete_open_attempt(
            exhibit.id,
            result_code,
            finished_at=finished_at,
            min_attempt_id=latest_run.start_attempt_id,
        )
        if attempt is None:
            attempt = active_store.add_attempt(
                exhibit.id,
                started_at=started_at,
                finished_at=finished_at,
                result=result_code,
                seen_solution=False,
            )
        attempt_recorded = True

    return CheckResult(
        exhibit=exhibit,
        run=latest_run,
        result=result_code,
        detail=detail,
        run_result=run_result,
        sandbox=sandbox,
        attempt=attempt,
        already_passed=already_passed,
        attempt_recorded=attempt_recorded,
    )
