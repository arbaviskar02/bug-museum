"""SQLite persistence layer for Bug Museum."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3

from bugmuseum.models import Exhibit, Repo

SCHEMA_VERSION = 1
DB_FILENAME = "bugmuseum.db"


class RepoAlreadyExistsError(Exception):
    """Raised when attempting to insert a repository path that already exists."""


class SchemaVersionError(Exception):
    """Raised when the database schema version is newer than this version supports."""


def default_db_path() -> Path:
    """Return the default SQLite path inside `~/.bugmuseum/` or `$BUGMUSEUM_HOME`."""
    override = os.environ.get("BUGMUSEUM_HOME")
    if override:
        return Path(override).expanduser() / DB_FILENAME
    return Path.home() / ".bugmuseum" / DB_FILENAME


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row_to_repo(row: sqlite3.Row) -> Repo:
    return Repo(
        id=int(row["id"]),
        path=str(row["path"]),
        python_path=str(row["python_path"]),
        added_at=str(row["added_at"]),
    )


def _row_to_exhibit(row: sqlite3.Row) -> Exhibit:
    return Exhibit(
        id=int(row["id"]),
        repo_id=int(row["repo_id"]),
        fix_sha=str(row["fix_sha"]),
        parent_sha=str(row["parent_sha"]),
        title=str(row["title"]),
        test_files=tuple(json.loads(row["test_files"])),
        status=str(row["status"]),
        reject_reason=row["reject_reason"],
    )


class Store:
    """SQLite store managing repositories, exhibits, and attempts.

    Each operation opens a short-lived connection, commits or rolls back, and
    closes the connection explicitly so database files are never left locked on
    Windows.
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = (
            Path(db_path).expanduser() if db_path is not None else default_db_path()
        )
        self.init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init_schema(self) -> None:
        """Create tables if needed and record schema version via `PRAGMA user_version`."""
        with self._connect() as conn:
            current_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current_version > SCHEMA_VERSION:
                raise SchemaVersionError(
                    f"Database schema version {current_version} is newer than "
                    f"supported version {SCHEMA_VERSION}."
                )
            if current_version == 0:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS repos (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        path TEXT NOT NULL UNIQUE,
                        python_path TEXT NOT NULL,
                        added_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS exhibits (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        repo_id INTEGER NOT NULL,
                        fix_sha TEXT NOT NULL,
                        parent_sha TEXT NOT NULL,
                        title TEXT NOT NULL,
                        test_files TEXT NOT NULL,
                        status TEXT NOT NULL,
                        reject_reason TEXT,
                        UNIQUE (repo_id, fix_sha),
                        FOREIGN KEY (repo_id) REFERENCES repos (id) ON DELETE CASCADE
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS attempts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        exhibit_id INTEGER NOT NULL,
                        started_at TEXT NOT NULL,
                        finished_at TEXT,
                        result TEXT,
                        seen_solution INTEGER NOT NULL DEFAULT 0,
                        FOREIGN KEY (exhibit_id) REFERENCES exhibits (id) ON DELETE CASCADE
                    )
                    """
                )
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def schema_version(self) -> int:
        """Return the current SQLite `PRAGMA user_version` value."""
        with self._connect() as conn:
            return int(conn.execute("PRAGMA user_version").fetchone()[0])

    def add_repo(
        self,
        path: str,
        python_path: str,
        added_at: str | None = None,
    ) -> Repo:
        """Insert a new repository row and return it."""
        timestamp = added_at if added_at is not None else _utc_now_iso()
        with self._connect() as conn:
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO repos (path, python_path, added_at)
                    VALUES (?, ?, ?)
                    """,
                    (path, python_path, timestamp),
                )
            except sqlite3.IntegrityError as exc:
                raise RepoAlreadyExistsError(
                    f"Repository already exists in store: {path}"
                ) from exc
            row = conn.execute(
                "SELECT id, path, python_path, added_at FROM repos WHERE id = ?",
                (cursor.lastrowid,),
            ).fetchone()
            return _row_to_repo(row)

    def get_repo_by_path(self, path: str) -> Repo | None:
        """Fetch a registered repository by its stored path, if present."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, path, python_path, added_at FROM repos WHERE path = ?",
                (path,),
            ).fetchone()
            return _row_to_repo(row) if row is not None else None

    def update_repo_python(self, repo_id: int, python_path: str) -> Repo:
        """Update `python_path` in place on an existing repository row."""
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE repos SET python_path = ? WHERE id = ?",
                (python_path, repo_id),
            )
            if cursor.rowcount == 0:
                raise LookupError(f"Repository id not found: {repo_id}")
            row = conn.execute(
                "SELECT id, path, python_path, added_at FROM repos WHERE id = ?",
                (repo_id,),
            ).fetchone()
            return _row_to_repo(row)

    def list_repos(self) -> list[Repo]:
        """Return all registered repositories ordered by id."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, path, python_path, added_at FROM repos ORDER BY id ASC"
            ).fetchall()
            return [_row_to_repo(row) for row in rows]

    def get_exhibit_by_sha(self, repo_id: int, fix_sha: str) -> Exhibit | None:
        """Fetch an exhibit by `(repo_id, fix_sha)`, if present."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    id, repo_id, fix_sha, parent_sha, title,
                    test_files, status, reject_reason
                FROM exhibits
                WHERE repo_id = ? AND fix_sha = ?
                """,
                (repo_id, fix_sha),
            ).fetchone()
            return _row_to_exhibit(row) if row is not None else None

    def add_exhibit(
        self,
        repo_id: int,
        fix_sha: str,
        parent_sha: str,
        title: str,
        test_files: tuple[str, ...] | list[str],
        status: str,
        reject_reason: str | None = None,
    ) -> Exhibit:
        """Insert a new exhibit row and return it."""
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO exhibits (
                    repo_id, fix_sha, parent_sha, title,
                    test_files, status, reject_reason
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    repo_id,
                    fix_sha,
                    parent_sha,
                    title,
                    json.dumps(list(test_files)),
                    status,
                    reject_reason,
                ),
            )
            row = conn.execute(
                """
                SELECT
                    id, repo_id, fix_sha, parent_sha, title,
                    test_files, status, reject_reason
                FROM exhibits
                WHERE id = ?
                """,
                (cursor.lastrowid,),
            ).fetchone()
            return _row_to_exhibit(row)

    def update_rejected_exhibit(
        self,
        exhibit_id: int,
        parent_sha: str,
        title: str,
        test_files: tuple[str, ...] | list[str],
        status: str,
        reject_reason: str | None = None,
    ) -> Exhibit:
        """Update a rejected exhibit row in place without modifying ready rows or attempts."""
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE exhibits
                SET parent_sha = ?, title = ?, test_files = ?, status = ?, reject_reason = ?
                WHERE id = ? AND status = 'rejected'
                """,
                (
                    parent_sha,
                    title,
                    json.dumps(list(test_files)),
                    status,
                    reject_reason,
                    exhibit_id,
                ),
            )
            if cursor.rowcount == 0:
                raise LookupError(f"Rejected exhibit id not found: {exhibit_id}")
            row = conn.execute(
                """
                SELECT
                    id, repo_id, fix_sha, parent_sha, title,
                    test_files, status, reject_reason
                FROM exhibits
                WHERE id = ?
                """,
                (exhibit_id,),
            ).fetchone()
            return _row_to_exhibit(row)

    def list_exhibits(self) -> list[tuple[Exhibit, str]]:
        """Return all exhibits paired with their repository path, ordered by id."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    e.id,
                    e.repo_id,
                    e.fix_sha,
                    e.parent_sha,
                    e.title,
                    e.test_files,
                    e.status,
                    e.reject_reason,
                    r.path AS repo_path
                FROM exhibits e
                JOIN repos r ON r.id = e.repo_id
                ORDER BY e.id ASC
                """
            ).fetchall()
            return [(_row_to_exhibit(row), str(row["repo_path"])) for row in rows]
