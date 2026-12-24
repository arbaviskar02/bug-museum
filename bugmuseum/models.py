"""Data models for Bug Museum."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Repo:
    """A registered Git repository and its configured Python interpreter."""

    id: int
    path: str
    python_path: str
    added_at: str


@dataclass(frozen=True)
class Exhibit:
    """A bug-fix commit discovered in a registered repository."""

    id: int
    repo_id: int
    fix_sha: str
    parent_sha: str
    title: str
    test_files: tuple[str, ...]
    status: str
    reject_reason: str | None = None


@dataclass(frozen=True)
class Attempt:
    """A practice attempt recorded against an exhibit."""

    id: int
    exhibit_id: int
    started_at: str
    finished_at: str | None
    result: str | None
    seen_solution: bool
