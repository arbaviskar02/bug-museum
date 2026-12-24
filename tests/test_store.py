"""Tests for bugmuseum.store."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest

from bugmuseum.store import (
    DB_FILENAME,
    SCHEMA_VERSION,
    RepoAlreadyExistsError,
    SchemaVersionError,
    Store,
    default_db_path,
)


def test_default_db_path_uses_bugmuseum_home(monkeypatch, tmp_path: Path) -> None:
    custom_home = tmp_path / "custom-home"
    monkeypatch.setenv("BUGMUSEUM_HOME", str(custom_home))
    assert default_db_path() == custom_home / DB_FILENAME


def test_default_db_path_uses_user_home(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("BUGMUSEUM_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert default_db_path() == tmp_path / ".bugmuseum" / DB_FILENAME


def test_schema_creates_tables_and_sets_user_version(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "bugmuseum.db"
    store = Store(db_path)

    assert db_path.exists()
    assert store.schema_version() == SCHEMA_VERSION == 1

    with closing(sqlite3.connect(db_path)) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert {"repos", "exhibits", "attempts"}.issubset(tables)

        repos_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(repos)").fetchall()
        ]
        exhibits_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(exhibits)").fetchall()
        ]
        attempts_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(attempts)").fetchall()
        ]

        assert repos_cols == ["id", "path", "python_path", "added_at"]
        assert exhibits_cols == [
            "id",
            "repo_id",
            "fix_sha",
            "parent_sha",
            "title",
            "test_files",
            "status",
            "reject_reason",
        ]
        assert attempts_cols == [
            "id",
            "exhibit_id",
            "started_at",
            "finished_at",
            "result",
            "seen_solution",
        ]


def test_rejects_newer_schema_version(tmp_path: Path) -> None:
    db_path = tmp_path / "future.db"
    with closing(sqlite3.connect(db_path)) as conn:
        with conn:
            conn.execute("PRAGMA user_version = 99")

    with pytest.raises(SchemaVersionError, match="99"):
        Store(db_path)


def test_repo_persists_across_store_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "bugmuseum.db"
    store = Store(db_path)
    created = store.add_repo("/repos/demo", "/repos/demo/.venv/bin/python")

    reopened = Store(db_path)
    repos = reopened.list_repos()
    assert repos == [created]
    assert reopened.get_repo_by_path("/repos/demo") == created


def test_add_repo_rejects_duplicate_path(tmp_path: Path) -> None:
    store = Store(tmp_path / "bugmuseum.db")
    store.add_repo("/repos/demo", "/usr/bin/python3")

    with pytest.raises(RepoAlreadyExistsError):
        store.add_repo("/repos/demo", "/other/python3")


def test_update_repo_python_updates_in_place(tmp_path: Path) -> None:
    store = Store(tmp_path / "bugmuseum.db")
    original = store.add_repo(
        "/repos/demo",
        "/old/python",
        added_at="2026-12-24T00:00:00+00:00",
    )

    updated = store.update_repo_python(original.id, "/new/python")
    assert updated.id == original.id
    assert updated.path == original.path
    assert updated.added_at == original.added_at
    assert updated.python_path == "/new/python"

    assert store.list_repos() == [updated]


def test_update_repo_python_missing_id_raises(tmp_path: Path) -> None:
    store = Store(tmp_path / "bugmuseum.db")
    with pytest.raises(LookupError):
        store.update_repo_python(999, "/new/python")


def test_exhibits_unique_constraint_and_foreign_keys(tmp_path: Path) -> None:
    db_path = tmp_path / "bugmuseum.db"
    store = Store(db_path)
    repo = store.add_repo("/repos/demo", "/usr/bin/python3")

    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            conn.execute(
                """
                INSERT INTO exhibits
                    (repo_id, fix_sha, parent_sha, title, test_files, status, reject_reason)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    repo.id,
                    "abc123",
                    "def456",
                    "fix: handle empty list",
                    json.dumps(["tests/test_app.py"]),
                    "ready",
                    None,
                ),
            )

        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    """
                    INSERT INTO exhibits
                        (repo_id, fix_sha, parent_sha, title, test_files, status, reject_reason)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        repo.id,
                        "abc123",
                        "def456",
                        "fix: duplicate",
                        json.dumps(["tests/test_app.py"]),
                        "ready",
                        None,
                    ),
                )

        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    """
                    INSERT INTO exhibits
                        (repo_id, fix_sha, parent_sha, title, test_files, status, reject_reason)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        9999,
                        "zzz999",
                        "yyy888",
                        "fix: orphan",
                        json.dumps(["tests/test_orphan.py"]),
                        "ready",
                        None,
                    ),
                )

    exhibits = store.list_exhibits()
    assert len(exhibits) == 1
    exhibit, repo_path = exhibits[0]
    assert repo_path == "/repos/demo"
    assert exhibit.fix_sha == "abc123"
    assert exhibit.test_files == ("tests/test_app.py",)
    assert exhibit.status == "ready"
    assert exhibit.reject_reason is None


def test_store_explicitly_closes_connections(monkeypatch, tmp_path: Path) -> None:
    closed_flags: list[bool] = []
    real_connect = sqlite3.connect

    class TrackingConnection(sqlite3.Connection):
        def close(self) -> None:
            closed_flags.append(True)
            super().close()

    def tracking_connect(*args, **kwargs):
        kwargs["factory"] = TrackingConnection
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", tracking_connect)

    store = Store(tmp_path / "bugmuseum.db")
    repo = store.add_repo("/repos/demo", "/usr/bin/python3")
    store.get_repo_by_path("/repos/demo")
    store.update_repo_python(repo.id, "/other/python3")
    store.list_repos()
    store.list_exhibits()
    store.schema_version()

    assert len(closed_flags) == 7
