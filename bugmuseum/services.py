"""Application services for Bug Museum."""

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import sys

from bugmuseum.models import Exhibit, Repo
from bugmuseum.store import RepoAlreadyExistsError, SchemaVersionError, Store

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
