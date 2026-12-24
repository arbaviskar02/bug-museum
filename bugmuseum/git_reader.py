"""Git history reader and file classifier for Bug Museum."""

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import subprocess


class GitError(Exception):
    """Raised when a Git command fails."""


@dataclass(frozen=True)
class CommitInfo:
    """Metadata for a candidate bug-fix commit."""

    sha: str
    parent_sha: str
    title: str


@dataclass(frozen=True)
class ChangedFile:
    """A single changed file between a parent commit and its fix commit."""

    status: str  # Git status code, e.g. "A", "M", "D"
    path: str  # POSIX relative path as reported by Git


def _run_git_bytes(repo_path: Path, args: list[str]) -> bytes:
    cmd = ["git", "-C", str(repo_path), *args]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise GitError(f"Could not run git ({exc})") from exc

    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise GitError(f"git {' '.join(args)} failed (exit {proc.returncode}): {stderr}")
    return proc.stdout


def _run_git_text(repo_path: Path, args: list[str]) -> str:
    return _run_git_bytes(repo_path, args).decode("utf-8", errors="replace")


def list_fix_commits(repo_path: str | Path) -> list[CommitInfo]:
    """Return non-merge, non-root commits whose subject starts with `fix:`.

    Commits are returned in chronological order (`--reverse`).
    """
    raw = _run_git_text(
        Path(repo_path),
        ["log", "--reverse", "--no-merges", "--format=%H%x1f%P%x1f%s%x1e"],
    )
    commits: list[CommitInfo] = []
    for record in raw.split("\x1e"):
        record = record.lstrip("\r\n")
        if not record:
            continue
        parts = record.split("\x1f", 2)
        if len(parts) != 3:
            continue
        sha, parents_raw, subject = parts
        parents = parents_raw.split()
        # Skip root commits (0 parents) and merge commits (>=2 parents).
        if len(parents) != 1:
            continue
        title = subject.rstrip("\r\n")
        if not title.startswith("fix:"):
            continue
        commits.append(CommitInfo(sha=sha, parent_sha=parents[0], title=title))
    return commits


def get_changed_files(
    repo_path: str | Path,
    parent_sha: str,
    fix_sha: str,
) -> list[ChangedFile]:
    """Return changed files between `parent_sha` and `fix_sha` with no renames."""
    raw = _run_git_bytes(
        Path(repo_path),
        ["diff", "--name-status", "--no-renames", "-z", parent_sha, fix_sha],
    )
    tokens = raw.split(b"\x00")
    changes: list[ChangedFile] = []
    i = 0
    while i + 1 < len(tokens):
        status_bytes = tokens[i]
        path_bytes = tokens[i + 1]
        i += 2
        if not status_bytes:
            continue
        status = status_bytes.decode("utf-8", errors="replace")
        path = path_bytes.decode("utf-8", errors="replace")
        changes.append(ChangedFile(status=status, path=path))
    return changes


def is_test_file(rel_path: str) -> bool:
    """Return True if a POSIX relative path counts as a test or test-support file."""
    posix_path = PurePosixPath(rel_path)
    if "tests" in posix_path.parts[:-1]:
        return True
    name = posix_path.name
    if name == "conftest.py":
        return True
    if name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")):
        return True
    return False


def is_pytest_test_module(rel_path: str) -> bool:
    """Return True if a POSIX relative path matches `test_*.py` or `*_test.py`."""
    name = PurePosixPath(rel_path).name
    return name.endswith(".py") and (
        name.startswith("test_") or name.endswith("_test.py")
    )


def split_changed_files(
    changes: list[ChangedFile],
) -> tuple[list[ChangedFile], list[ChangedFile]]:
    """Split changed files into `(test_changes, source_changes)`."""
    test_changes: list[ChangedFile] = []
    source_changes: list[ChangedFile] = []
    for change in changes:
        if is_test_file(change.path):
            test_changes.append(change)
        else:
            source_changes.append(change)
    return test_changes, source_changes


def export_archive(repo_path: str | Path, sha: str, dest_tar_path: str | Path) -> None:
    """Export a commit snapshot as a tar archive using `git archive`."""
    _run_git_bytes(
        Path(repo_path),
        ["archive", "--format=tar", f"--output={dest_tar_path}", sha],
    )


def read_blob(repo_path: str | Path, sha: str, rel_path: str) -> bytes:
    """Read raw file bytes at `rel_path` from commit `sha`."""
    return _run_git_bytes(Path(repo_path), ["show", f"{sha}:{rel_path}"])
