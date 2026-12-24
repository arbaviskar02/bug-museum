"""Tests for bugmuseum.cli and bugmuseum.services."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import venv

import pytest

from bugmuseum.cli import main
from bugmuseum.services import (
    INTERPRETER_PROBE_TIMEOUT_SECONDS,
    _select_default_interpreter,
    init_repo,
)
from bugmuseum.store import DB_FILENAME, Store


def _make_git_dir_repo(path: Path) -> Path:
    (path / ".git").mkdir(parents=True)
    return path


def _venv_executable(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _make_real_venv_python(venv_dir: Path) -> Path:
    venv.create(venv_dir, with_pip=False)
    return _venv_executable(venv_dir)


def _create_symlink_or_skip(link_path: Path, target_path: Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        link_path.symlink_to(target_path)
    except OSError as exc:
        pytest.skip(f"Symlinks are not permitted in this environment: {exc}")


def _run_cli(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["BUGMUSEUM_HOME"] = str(home)
    return subprocess.run(
        [sys.executable, "-m", "bugmuseum", *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_list_empty_state(tmp_path: Path) -> None:
    bm_home = tmp_path / "bm-home"
    proc = _run_cli(bm_home, "list")
    assert proc.returncode == 0
    assert "No repositories registered." in proc.stdout
    assert "No exhibits yet." in proc.stdout


def test_init_and_list_survive_process_restart(tmp_path: Path) -> None:
    bm_home = tmp_path / "bm-home"
    repo = _make_git_dir_repo(tmp_path / "sample-repo")

    init_proc = _run_cli(bm_home, "init", str(repo))
    assert init_proc.returncode == 0
    assert "Registered repo #1:" in init_proc.stdout
    assert str(repo.resolve()) in init_proc.stdout
    assert "current interpreter" in init_proc.stdout
    assert os.path.abspath(sys.executable) in init_proc.stdout

    list_proc = _run_cli(bm_home, "list")
    assert list_proc.returncode == 0
    assert str(repo.resolve()) in list_proc.stdout
    assert os.path.abspath(sys.executable) in list_proc.stdout
    assert "No exhibits yet." in list_proc.stdout


def test_init_accepts_git_file_for_worktree_or_submodule(
    monkeypatch, tmp_path: Path
) -> None:
    bm_home = tmp_path / "bm-home"
    monkeypatch.setenv("BUGMUSEUM_HOME", str(bm_home))

    worktree = tmp_path / "wt-repo"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: /some/repo/.git/worktrees/wt\n")

    result = init_repo(worktree)
    assert result.action == "registered"
    assert result.repo.path == str(worktree.resolve())


def test_init_prefers_repo_venv_without_resolving_symlinks(
    monkeypatch, tmp_path: Path
) -> None:
    bm_home = tmp_path / "bm-home"
    monkeypatch.setenv("BUGMUSEUM_HOME", str(bm_home))

    repo = _make_git_dir_repo(tmp_path / "venv-repo")
    base_python = Path(os.path.realpath(sys.executable))
    venv_python = _venv_executable(repo / ".venv")
    _create_symlink_or_skip(venv_python, base_python)

    result = init_repo(repo)
    assert result.action == "registered"
    assert result.python_source == "repo .venv"
    assert result.repo.python_path == os.path.abspath(str(venv_python))
    assert result.repo.python_path != os.path.realpath(str(venv_python))


def test_init_windows_venv_path_is_detected(monkeypatch, tmp_path: Path) -> None:
    repo = _make_git_dir_repo(tmp_path / "win-repo")
    win_python = repo / ".venv" / "Scripts" / "python.exe"
    win_python.parent.mkdir(parents=True)
    win_python.write_text("", encoding="utf-8")

    probed_commands: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        probed_commands.append(cmd)
        assert kwargs["timeout"] == INTERPRETER_PROBE_TIMEOUT_SECONDS
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout="BUGMUSEUM_PY:3\n",
            stderr="",
        )

    monkeypatch.setattr("bugmuseum.services.os.name", "nt")
    monkeypatch.setattr("bugmuseum.services.subprocess.run", fake_run)
    chosen_python, source = _select_default_interpreter(repo)
    assert source == "repo .venv"
    assert chosen_python == os.path.abspath(str(win_python))
    assert probed_commands[0][0] == os.path.abspath(str(win_python))


def test_init_falls_back_when_venv_python_is_invalid(
    monkeypatch, tmp_path: Path
) -> None:
    bm_home = tmp_path / "bm-home"
    monkeypatch.setenv("BUGMUSEUM_HOME", str(bm_home))

    repo = _make_git_dir_repo(tmp_path / "broken-venv-repo")
    venv_python = _venv_executable(repo / ".venv")
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("", encoding="utf-8")
    if os.name != "nt":
        venv_python.chmod(venv_python.stat().st_mode | stat.S_IXUSR)

    result = init_repo(repo)
    assert result.python_source == "current interpreter"
    assert result.repo.python_path == os.path.abspath(sys.executable)


def test_init_explicit_python_preserves_symlink_and_relative_path(
    monkeypatch, tmp_path: Path
) -> None:
    bm_home = tmp_path / "bm-home"
    monkeypatch.setenv("BUGMUSEUM_HOME", str(bm_home))
    monkeypatch.chdir(tmp_path)

    repo = _make_git_dir_repo(tmp_path / "explicit-repo")
    base_python = Path(os.path.realpath(sys.executable))
    exe_name = "python.exe" if os.name == "nt" else "python"
    symlink_python = tmp_path / "custom-venv" / "bin" / exe_name
    _create_symlink_or_skip(symlink_python, base_python)

    relative_python = Path("custom-venv") / "bin" / exe_name
    result = init_repo(repo, python_path=relative_python)

    expected = os.path.abspath(str(relative_python))
    assert result.python_source == "explicit"
    assert result.repo.python_path == expected
    assert result.repo.python_path != os.path.realpath(expected)


def test_duplicate_init_without_python_fails_without_modifying_row(
    tmp_path: Path,
) -> None:
    bm_home = tmp_path / "bm-home"
    repo = _make_git_dir_repo(tmp_path / "dup-repo")

    first = _run_cli(bm_home, "init", str(repo))
    assert first.returncode == 0

    store = Store(bm_home / DB_FILENAME)
    original = store.get_repo_by_path(str(repo.resolve()))
    assert original is not None

    second = _run_cli(bm_home, "init", str(repo))
    assert second.returncode != 0
    assert "already registered" in second.stderr.lower()

    after = store.get_repo_by_path(str(repo.resolve()))
    assert after == original


def test_duplicate_init_with_python_updates_row_in_place(tmp_path: Path) -> None:
    bm_home = tmp_path / "bm-home"
    repo = _make_git_dir_repo(tmp_path / "update-repo")
    new_python = _make_real_venv_python(tmp_path / "other-venv")

    first = _run_cli(bm_home, "init", str(repo))
    assert first.returncode == 0

    store = Store(bm_home / DB_FILENAME)
    original = store.get_repo_by_path(str(repo.resolve()))
    assert original is not None

    second = _run_cli(bm_home, "init", str(repo), "--python", str(new_python))
    assert second.returncode == 0
    assert "Updated repo #1:" in second.stdout
    assert os.path.abspath(str(new_python)) in second.stdout
    assert "explicit" in second.stdout

    updated = store.get_repo_by_path(str(repo.resolve()))
    assert updated is not None
    assert updated.id == original.id
    assert updated.added_at == original.added_at
    assert updated.python_path == os.path.abspath(str(new_python))


def test_duplicate_init_with_invalid_python_leaves_row_unchanged(
    tmp_path: Path,
) -> None:
    bm_home = tmp_path / "bm-home"
    repo = _make_git_dir_repo(tmp_path / "invalid-update-repo")

    assert _run_cli(bm_home, "init", str(repo)).returncode == 0
    store = Store(bm_home / DB_FILENAME)
    original = store.get_repo_by_path(str(repo.resolve()))
    assert original is not None

    missing = tmp_path / "does-not-exist" / "python"
    proc = _run_cli(bm_home, "init", str(repo), "--python", str(missing))
    assert proc.returncode != 0
    assert "not found" in proc.stderr.lower()
    assert store.get_repo_by_path(str(repo.resolve())) == original


def test_init_validation_errors(monkeypatch, tmp_path: Path, capsys) -> None:
    bm_home = tmp_path / "bm-home"
    monkeypatch.setenv("BUGMUSEUM_HOME", str(bm_home))

    assert main(["init", str(tmp_path / "missing")]) == 1
    assert "does not exist" in capsys.readouterr().err.lower()

    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("hi", encoding="utf-8")
    assert main(["init", str(not_a_dir)]) == 1
    assert "not a directory" in capsys.readouterr().err.lower()

    non_git = tmp_path / "plain-dir"
    non_git.mkdir()
    assert main(["init", str(non_git)]) == 1
    assert "not a git repository" in capsys.readouterr().err.lower()

    valid_repo = _make_git_dir_repo(tmp_path / "valid-repo")
    empty_file = tmp_path / "empty-python"
    empty_file.write_text("", encoding="utf-8")
    assert main(["init", str(valid_repo), "--python", str(empty_file)]) == 1
    err = capsys.readouterr().err.lower()
    if os.name == "nt":
        assert "could not run python interpreter" in err
    else:
        assert "not executable" in err


def test_init_rejects_empty_executable_file(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    bm_home = tmp_path / "bm-home"
    monkeypatch.setenv("BUGMUSEUM_HOME", str(bm_home))

    valid_repo = _make_git_dir_repo(tmp_path / "empty-exec-repo")
    empty_exec = tmp_path / "empty-exec-python"
    empty_exec.write_text("", encoding="utf-8")
    if os.name != "nt":
        empty_exec.chmod(empty_exec.stat().st_mode | stat.S_IXUSR)

    assert main(["init", str(valid_repo), "--python", str(empty_exec)]) == 1
    assert "could not run python interpreter" in capsys.readouterr().err.lower()


def test_init_rejects_non_python_python2_and_timeout(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    bm_home = tmp_path / "bm-home"
    monkeypatch.setenv("BUGMUSEUM_HOME", str(bm_home))

    valid_repo = _make_git_dir_repo(tmp_path / "probe-errors-repo")
    candidate = tmp_path / "fake-python"
    candidate.write_text("", encoding="utf-8")
    if os.name != "nt":
        candidate.chmod(candidate.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(
        "bugmuseum.services.subprocess.run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="", stderr=""
        ),
    )
    assert main(["init", str(valid_repo), "--python", str(candidate)]) == 1
    assert "not a valid python 3 interpreter" in capsys.readouterr().err.lower()

    monkeypatch.setattr(
        "bugmuseum.services.subprocess.run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="BUGMUSEUM_PY:2\n", stderr=""
        ),
    )
    assert main(["init", str(valid_repo), "--python", str(candidate)]) == 1
    assert "python 3 interpreter required" in capsys.readouterr().err.lower()

    def raise_timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr("bugmuseum.services.subprocess.run", raise_timeout)
    assert main(["init", str(valid_repo), "--python", str(candidate)]) == 1
    assert "timed out" in capsys.readouterr().err.lower()


def test_list_displays_seeded_exhibits(monkeypatch, tmp_path: Path, capsys) -> None:
    bm_home = tmp_path / "bm-home"
    monkeypatch.setenv("BUGMUSEUM_HOME", str(bm_home))

    repo = _make_git_dir_repo(tmp_path / "my-project")
    assert main(["init", str(repo)]) == 0
    capsys.readouterr()

    db_path = bm_home / DB_FILENAME
    with closing(sqlite3.connect(db_path)) as conn:
        with conn:
            conn.execute(
                """
                INSERT INTO exhibits
                    (repo_id, fix_sha, parent_sha, title, test_files, status, reject_reason)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    1,
                    "111111",
                    "000000",
                    "fix: prevent division by zero",
                    json.dumps(["tests/test_math.py"]),
                    "ready",
                    None,
                ),
            )

    assert main(["list"]) == 0
    out = capsys.readouterr().out
    assert "my-project" in out
    assert "ready" in out
    assert "fix: prevent division by zero" in out
