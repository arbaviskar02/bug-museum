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


@dataclass(frozen=True)
class RunResult:
    """Structured result from running pytest inside an isolated snapshot."""

    exit_code: int | None
    collected: int = 0
    passed: int = 0
    failed: int = 0
    collection_errors: int = 0
    setup_errors: int = 0
    teardown_errors: int = 0
    timed_out: bool = False
    leaked_imports: tuple[str, ...] = ()
    output: str = ""
    error: str | None = None
