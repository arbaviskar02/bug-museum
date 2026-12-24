"""Snapshot and replay workspace builder for Bug Museum."""

from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile

from bugmuseum.git_reader import ChangedFile, export_archive, is_test_file, read_blob

EXCLUDED_WORKSPACE_DIRS = frozenset({".git", ".venv", "venv", "__pycache__", ".pytest_cache"})
_EXCLUDED_SUFFIXES = (".pyc", ".pyo")
_RUN_DIR_RE = re.compile(r"^run-([1-9][0-9]*)$")
_RUNS_STATE_FILE = ".runs.json"


class WorkspaceError(Exception):
    """Raised when building, copying, or extracting a workspace fails."""


@dataclass(frozen=True)
class RunInfo:
    """Metadata about a replay run directory (`exhibit-<id>/run-<n>`)."""

    number: int
    path: Path
    start_attempt_id: int | None


@dataclass(frozen=True)
class CheckSandboxResult:
    """Summary of test/support files reconciled inside a check sandbox."""

    removed_test_files: tuple[str, ...]
    restored_test_files: tuple[str, ...]


def _validate_relative_posix_path(rel_path: str) -> PurePosixPath:
    if not rel_path or "\x00" in rel_path:
        raise WorkspaceError(f"Unsafe archive path: {rel_path!r}")
    if "\\" in rel_path:
        raise WorkspaceError(f"Unsafe archive path: {rel_path!r}")
    posix = PurePosixPath(rel_path)
    if posix.is_absolute() or ".." in posix.parts:
        raise WorkspaceError(f"Unsafe archive path: {rel_path!r}")
    # Guard against Windows drive letters like "C:foo" or "C:/foo".
    if posix.parts and ":" in posix.parts[0]:
        raise WorkspaceError(f"Unsafe archive path: {rel_path!r}")
    return posix


def _is_within(path: Path, root: Path) -> bool:
    try:
        return (
            os.path.commonpath(
                [os.path.normcase(os.path.realpath(path)), os.path.normcase(os.path.realpath(root))]
            )
            == os.path.normcase(os.path.realpath(root))
        )
    except ValueError:
        return False


def _clear_readonly_and_retry(func, path, _exc) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        raise


def rmtree_safe(path: Path) -> None:
    """Remove a directory tree, clearing read-only attributes (Windows `.git/objects`)."""
    if not path.exists():
        return
    try:
        shutil.rmtree(path, onexc=_clear_readonly_and_retry)
    except TypeError:
        # Python 3.11 uses `onerror(func, path, exc_info)`.
        shutil.rmtree(path, onerror=_clear_readonly_and_retry)


def _safe_extract_tar(tar_path: Path, dest_dir: Path) -> None:
    root = dest_dir.resolve()
    with tarfile.open(tar_path, "r:") as tf:
        for member in tf.getmembers():
            posix = _validate_relative_posix_path(member.name)
            if not posix.parts or posix.parts == (".",):
                continue
            target = (root / Path(*posix.parts)).resolve(strict=False)
            if not _is_within(target, root):
                raise WorkspaceError(f"Archive entry escapes snapshot: {member.name!r}")
            if member.issym() or member.islnk():
                link_target = PurePosixPath(member.linkname)
                if link_target.is_absolute():
                    raise WorkspaceError(
                        f"Refusing absolute link in archive: {member.name!r}"
                    )
                resolved_link = (target.parent / Path(*link_target.parts)).resolve(
                    strict=False
                )
                if not _is_within(resolved_link, root):
                    raise WorkspaceError(
                        f"Refusing escaping link in archive: {member.name!r}"
                    )
            if member.isdev():
                raise WorkspaceError(
                    f"Refusing device node in archive: {member.name!r}"
                )
            if hasattr(tarfile, "data_filter"):
                tf.extract(member, dest_dir, filter="data")
            else:
                tf.extract(member, dest_dir)


def _extract_commit(repo_path: Path, sha: str, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tar_tmp:
        tar_path = Path(tar_tmp) / "snapshot.tar"
        export_archive(repo_path, sha, tar_path)
        _safe_extract_tar(tar_path, dest_dir)


def build_fix_snapshot(
    repo_path: str | Path,
    fix_sha: str,
    dest_dir: str | Path,
) -> Path:
    """Export `fix_sha` into `dest_dir` and return `dest_dir`."""
    dest = Path(dest_dir)
    _extract_commit(Path(repo_path), fix_sha, dest)
    return dest


def build_parent_snapshot(
    repo_path: str | Path,
    parent_sha: str,
    fix_sha: str,
    test_changes: list[ChangedFile],
    dest_dir: str | Path,
) -> Path:
    """Export `parent_sha` into `dest_dir` and overlay changed test files from `fix_sha`."""
    repo = Path(repo_path)
    dest = Path(dest_dir)
    _extract_commit(repo, parent_sha, dest)
    root = dest.resolve()

    for change in test_changes:
        posix = _validate_relative_posix_path(change.path)
        target = dest / Path(*posix.parts)
        if not _is_within(target, root):
            raise WorkspaceError(f"Test path escapes snapshot: {change.path!r}")
        if change.status.startswith("D"):
            if target.is_file() or target.is_symlink():
                target.unlink()
            continue
        content = read_blob(repo, fix_sha, change.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    return dest


def exhibit_workspace_root(db_path: str | Path, exhibit_id: int) -> Path:
    """Return `<bugmuseum_home>/workspaces/exhibit-<id>`."""
    return Path(db_path).parent / "workspaces" / f"exhibit-{exhibit_id}"


def _read_runs_state(exhibit_root: Path) -> dict[str, int]:
    state_path = exhibit_root / _RUNS_STATE_FILE
    if not state_path.is_file():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    result: dict[str, int] = {}
    for key, value in data.items():
        if isinstance(key, str) and isinstance(value, int):
            result[key] = value
    return result


def record_run_start_attempt(
    exhibit_root: Path,
    run_number: int,
    start_attempt_id: int,
) -> None:
    """Persist the starting attempt ID for `run-<n>` outside the run directory."""
    exhibit_root.mkdir(parents=True, exist_ok=True)
    state = _read_runs_state(exhibit_root)
    state[str(run_number)] = start_attempt_id
    state_path = exhibit_root / _RUNS_STATE_FILE
    tmp_path = exhibit_root / f"{_RUNS_STATE_FILE}.tmp"
    tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp_path, state_path)


def list_runs(exhibit_root: Path) -> list[RunInfo]:
    """List `run-<n>` directories under `exhibit_root`, sorted numerically."""
    if not exhibit_root.is_dir():
        return []
    state = _read_runs_state(exhibit_root)
    runs: list[RunInfo] = []
    for entry in exhibit_root.iterdir():
        if not entry.is_dir():
            continue
        match = _RUN_DIR_RE.match(entry.name)
        if not match:
            continue
        number = int(match.group(1))
        runs.append(
            RunInfo(
                number=number,
                path=entry,
                start_attempt_id=state.get(str(number)),
            )
        )
    runs.sort(key=lambda r: r.number)
    return runs


def get_latest_run(exhibit_root: Path) -> RunInfo | None:
    """Return the highest-numbered `run-<n>` under `exhibit_root`, if any."""
    runs = list_runs(exhibit_root)
    return runs[-1] if runs else None


def _run_git_local(workdir: Path, args: list[str]) -> None:
    cmd = ["git", "-C", str(workdir), *args]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise WorkspaceError(f"Could not run git ({exc})") from exc
    if proc.returncode != 0:
        raise WorkspaceError(
            f"git {' '.join(args)} failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )


def create_replay_workspace(
    repo_path: str | Path,
    parent_sha: str,
    fix_sha: str,
    test_changes: list[ChangedFile],
    exhibit_root: Path,
    run_number: int,
) -> Path:
    """Create `exhibit-<id>/run-<n>` with no old Git history and one baseline commit."""
    exhibit_root.mkdir(parents=True, exist_ok=True)
    target_dir = exhibit_root / f"run-{run_number}"
    if target_dir.exists():
        raise WorkspaceError(f"Replay run already exists: {target_dir}")

    staging_dir = Path(tempfile.mkdtemp(prefix=f".run-{run_number}-", dir=exhibit_root))
    try:
        build_parent_snapshot(repo_path, parent_sha, fix_sha, test_changes, staging_dir)
        _run_git_local(staging_dir, ["init"])
        _run_git_local(staging_dir, ["add", "-A"])
        _run_git_local(
            staging_dir,
            [
                "-c",
                "user.name=Bug Museum",
                "-c",
                "user.email=bugmuseum@localhost",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "--allow-empty",
                "-m",
                "exercise baseline",
            ],
        )
        os.replace(staging_dir, target_dir)
    except Exception:
        rmtree_safe(staging_dir)
        raise

    return target_dir


def _copy_workspace_sources(src_dir: Path, dest_dir: Path) -> None:
    """Copy user workspace files into `dest_dir`, skipping excluded dirs and bytecode."""
    src_root = src_dir.resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)

    for current_root, dirs, files in os.walk(src_dir):
        dirs[:] = [d for d in dirs if d not in EXCLUDED_WORKSPACE_DIRS]
        current_path = Path(current_root)
        rel_dir = current_path.relative_to(src_dir)
        for name in files:
            if name.endswith(_EXCLUDED_SUFFIXES):
                continue
            src_file = current_path / name
            if src_file.is_symlink():
                if not _is_within(src_file, src_root):
                    continue
            dst_file = dest_dir / rel_dir / name
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)


def _walk_test_files(root: Path) -> dict[str, Path]:
    """Return `{posix_rel_path: full_path}` for test/support files, excluding venvs/.git."""
    found: dict[str, Path] = {}
    for current_root, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in EXCLUDED_WORKSPACE_DIRS]
        current_path = Path(current_root)
        for name in files:
            if name.endswith(_EXCLUDED_SUFFIXES):
                continue
            full_path = current_path / name
            rel_posix = full_path.relative_to(root).as_posix()
            if is_test_file(rel_posix):
                found[rel_posix] = full_path
    return found


def build_check_sandbox(
    workspace_dir: str | Path,
    repo_path: str | Path,
    parent_sha: str,
    fix_sha: str,
    test_changes: list[ChangedFile],
    check_dir: str | Path,
) -> CheckSandboxResult:
    """Build a clean check sandbox keeping user source edits and restoring canonical tests.

    `.venv`, `venv`, `.git`, `__pycache__`, and `.pytest_cache` are excluded from
    both copying and test-file deletion.
    """
    workspace = Path(workspace_dir)
    check = Path(check_dir)
    _copy_workspace_sources(workspace, check)

    with tempfile.TemporaryDirectory() as canonical_tmp:
        canonical_dir = Path(canonical_tmp) / "canonical"
        build_parent_snapshot(repo_path, parent_sha, fix_sha, test_changes, canonical_dir)

        existing_tests = _walk_test_files(check)
        canonical_tests = _walk_test_files(canonical_dir)

        removed: list[str] = []
        restored: list[str] = []

        # Compare bytes first so output accurately reports modified/added/deleted tests.
        for rel_posix, full_path in sorted(existing_tests.items()):
            canonical_file = canonical_tests.get(rel_posix)
            if canonical_file is None:
                removed.append(rel_posix)
            elif full_path.read_bytes() != canonical_file.read_bytes():
                restored.append(rel_posix)
            full_path.unlink()

        for rel_posix, canonical_file in sorted(canonical_tests.items()):
            if rel_posix not in existing_tests:
                restored.append(rel_posix)
            target = check / Path(*PurePosixPath(rel_posix).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(canonical_file.read_bytes())

    return CheckSandboxResult(
        removed_test_files=tuple(removed),
        restored_test_files=tuple(sorted(restored)),
    )
