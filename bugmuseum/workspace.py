"""Snapshot workspace builder for Bug Museum validation."""

import os
from pathlib import Path, PurePosixPath
import tarfile
import tempfile

from bugmuseum.git_reader import ChangedFile, export_archive, read_blob


class WorkspaceError(Exception):
    """Raised when building or extracting a snapshot fails."""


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
