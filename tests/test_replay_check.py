"""Integration tests for Phase 3 replay and check using throwaway Git repos."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import venv

from bugmuseum.git_reader import get_changed_files, split_changed_files
from bugmuseum.services import check_exhibit, init_repo, replay_exhibit, scan_repo
from bugmuseum.store import DB_FILENAME, Store
from bugmuseum.workspace import build_check_sandbox, exhibit_workspace_root


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    return repo


def _commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    for rel_path, content in files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _venv_executable(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _run_cli(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["BUGMUSEUM_HOME"] = str(home)
    return subprocess.run(
        [sys.executable, "-m", "bugmuseum", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )


def _setup_ready_exhibit(tmp_path: Path):
    repo = _init_git_repo(tmp_path / "sample-repo")
    parent_sha = _commit_files(
        repo,
        {
            "app.py": (
                "from legacy import BAD_OFFSET\n"
                "def add(a, b):\n"
                "    return a - b + BAD_OFFSET\n"
            ),
            "legacy.py": "BAD_OFFSET = 0\n",
            "tests/conftest.py": (
                "import pytest\n"
                "@pytest.fixture\n"
                "def pair():\n"
                "    return (2, 3)\n"
            ),
            "tests/fixtures/expected.json": json.dumps({"sum": 5}),
            "tests/test_app.py": (
                "import json\n"
                "from pathlib import Path\n"
                "from app import add\n"
                "def test_add(pair):\n"
                "    expected = json.loads((Path(__file__).parent / 'fixtures' / 'expected.json').read_text(encoding='utf-8'))['sum']\n"
                "    assert add(*pair) == expected\n"
            ),
        },
        "init: buggy adder",
    )
    fix_sha = _commit_files(
        repo,
        {
            "app.py": (
                "from legacy import BAD_OFFSET\n"
                "def add(a, b):\n"
                "    return a + b + BAD_OFFSET  # UNIQUE_FIX_MARKER_98765\n"
            ),
            "tests/test_app.py": (
                "import json\n"
                "from pathlib import Path\n"
                "from app import add\n"
                "def test_add(pair):\n"
                "    expected = json.loads((Path(__file__).parent / 'fixtures' / 'expected.json').read_text(encoding='utf-8'))['sum']\n"
                "    assert add(*pair) == expected\n"
                "def test_add_zero():\n"
                "    assert add(0, 4) == 4\n"
            ),
        },
        "fix: add instead of subtract SECRET_TITLE_TOKEN",
    )
    bm_home = tmp_path / "bm-home"
    store = Store(bm_home / DB_FILENAME)
    registered = init_repo(repo, python_path=sys.executable, store=store).repo
    summary = scan_repo(registered, store)
    assert summary.ready == 1
    exhibit = store.get_exhibit_by_sha(registered.id, fix_sha)
    assert exhibit is not None
    return repo, bm_home, store, exhibit, parent_sha, fix_sha


def test_replay_has_no_history_or_fix_trace_and_full_cycle(tmp_path: Path) -> None:
    repo, bm_home, store, exhibit, parent_sha, fix_sha = _setup_ready_exhibit(tmp_path)

    replay_proc = _run_cli(bm_home, "replay", str(exhibit.id))
    assert replay_proc.returncode == 0
    assert f"run-1" in replay_proc.stdout

    ws = exhibit_workspace_root(bm_home / DB_FILENAME, exhibit.id) / "run-1"
    assert ws.is_dir()
    # Replay folder must live outside the original repo.
    assert repo.resolve() not in ws.resolve().parents

    # Only one baseline commit, no remotes, no original SHA or title or fix text.
    commits = _git(ws, "log", "--all", "--format=%H").splitlines()
    assert len(commits) == 1
    assert commits[0] != parent_sha
    assert commits[0] != fix_sha

    subjects = _git(ws, "log", "--all", "--format=%s")
    assert "fix:" not in subjects
    assert "SECRET_TITLE_TOKEN" not in subjects
    assert _git(ws, "remote") == ""

    for path in ws.rglob("*"):
        if path.is_file():
            raw = path.read_bytes()
            assert fix_sha.encode("utf-8") not in raw
            assert b"UNIQUE_FIX_MARKER_98765" not in raw
            assert b"SECRET_TITLE_TOKEN" not in raw

    # Open attempt recorded by replay.
    attempts = store.list_attempts(exhibit.id)
    assert len(attempts) == 1
    assert attempts[0].finished_at is None
    assert attempts[0].result is None
    assert attempts[0].seen_solution is False

    # Check before fixing fails and completes the open attempt.
    fail_proc = _run_cli(bm_home, "check", str(exhibit.id))
    assert fail_proc.returncode == 1
    assert "Result: fail" in fail_proc.stdout

    attempts = store.list_attempts(exhibit.id)
    assert len(attempts) == 1
    assert attempts[0].finished_at is not None
    assert attempts[0].result == "fail"

    # Manual fix inside run-1 passes and records a second attempt.
    (ws / "app.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    pass_proc = _run_cli(bm_home, "check", str(exhibit.id))
    assert pass_proc.returncode == 0
    assert "Result: pass" in pass_proc.stdout

    attempts = store.list_attempts(exhibit.id)
    assert [a.result for a in attempts] == ["fail", "pass"]
    assert all(a.finished_at is not None and not a.seen_solution for a in attempts)


def test_replay_refuses_until_pass_then_creates_run_2_without_overwriting(
    tmp_path: Path,
) -> None:
    _repo, bm_home, store, exhibit, _parent_sha, _fix_sha = _setup_ready_exhibit(tmp_path)

    r1 = replay_exhibit(exhibit.id, store=store)
    assert r1.run_number == 1
    run1_dir = r1.workspace_path
    (run1_dir / "app.py").write_text("# user edit\ndef add(a, b):\n    return a - b\n", encoding="utf-8")
    (run1_dir / "notes.txt").write_text("keep my notes\n", encoding="utf-8")

    # Refuses while open (not yet passed).
    refused_open = _run_cli(bm_home, "replay", str(exhibit.id))
    assert refused_open.returncode == 1
    assert str(run1_dir) in refused_open.stderr
    assert (run1_dir / "notes.txt").read_text(encoding="utf-8") == "keep my notes\n"
    assert len(store.list_attempts(exhibit.id)) == 1

    # Check fails; replay still refuses.
    assert check_exhibit(exhibit.id, store=store).result == "fail"
    refused_fail = _run_cli(bm_home, "replay", str(exhibit.id))
    assert refused_fail.returncode == 1
    assert str(run1_dir) in refused_fail.stderr
    assert len(store.list_attempts(exhibit.id)) == 1

    # Fix run-1 and pass.
    (run1_dir / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    assert check_exhibit(exhibit.id, store=store).result == "pass"
    assert len(store.list_attempts(exhibit.id)) == 2

    # Replay after pass creates run-2 without touching run-1.
    r2 = replay_exhibit(exhibit.id, store=store)
    assert r2.run_number == 2
    run2_dir = r2.workspace_path
    assert run2_dir != run1_dir
    assert run1_dir.is_dir()
    assert (run1_dir / "notes.txt").read_text(encoding="utf-8") == "keep my notes\n"
    assert "return a + b" in (run1_dir / "app.py").read_text(encoding="utf-8")
    assert "return a - b" in (run2_dir / "app.py").read_text(encoding="utf-8")

    # Check uses run-2 (fails twice), and replay MUST still refuse showing run-2!
    assert check_exhibit(exhibit.id, store=store).result == "fail"
    assert check_exhibit(exhibit.id, store=store).result == "fail"
    assert [a.result for a in store.list_attempts(exhibit.id)] == [
        "fail",
        "pass",
        "fail",
        "fail",
    ]
    refused_run2 = _run_cli(bm_home, "replay", str(exhibit.id))
    assert refused_run2.returncode == 1
    assert str(run2_dir) in refused_run2.stderr
    assert not (exhibit_workspace_root(bm_home / DB_FILENAME, exhibit.id) / "run-3").exists()


def test_repeated_check_after_pass_shows_result_and_adds_no_attempt(
    tmp_path: Path,
) -> None:
    _repo, bm_home, store, exhibit, _parent_sha, _fix_sha = _setup_ready_exhibit(tmp_path)

    r1 = replay_exhibit(exhibit.id, store=store)
    (r1.workspace_path / "app.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    first = check_exhibit(exhibit.id, store=store)
    assert first.result == "pass"
    assert first.attempt_recorded is True
    attempts_after_pass = store.list_attempts(exhibit.id)
    assert [a.result for a in attempts_after_pass] == ["pass"]

    # Repeated check while passing prints note and adds no attempt.
    again_pass = _run_cli(bm_home, "check", str(exhibit.id))
    assert again_pass.returncode == 0
    assert "Result: pass" in again_pass.stdout
    assert "no new attempt was recorded" in again_pass.stdout
    assert store.list_attempts(exhibit.id) == attempts_after_pass

    # Even breaking the code and checking again records no new attempt on this passed run.
    (r1.workspace_path / "app.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8"
    )
    again_fail = _run_cli(bm_home, "check", str(exhibit.id))
    assert again_fail.returncode == 1
    assert "Result: fail" in again_fail.stdout
    assert "no new attempt was recorded" in again_fail.stdout
    assert store.list_attempts(exhibit.id) == attempts_after_pass


def test_check_restores_tests_and_keeps_source_edits_new_and_deleted_files(
    tmp_path: Path,
) -> None:
    _repo, _bm_home, store, exhibit, _parent_sha, _fix_sha = _setup_ready_exhibit(tmp_path)
    ws = replay_exhibit(exhibit.id, store=store).workspace_path

    # Tamper with tests, JSON fixture, conftest, delete a test? Add rogue test file.
    (ws / "tests" / "test_app.py").write_text("def test_cheat():\n    assert True\n", encoding="utf-8")
    (ws / "tests" / "fixtures" / "expected.json").write_text(json.dumps({"sum": -1}), encoding="utf-8")
    (ws / "tests" / "conftest.py").write_text("import pytest\n@pytest.fixture\ndef pair():\n    return (0, -1)\n", encoding="utf-8")
    (ws / "tests" / "test_rogue.py").write_text("def test_rogue():\n    assert True\n", encoding="utf-8")

    # Source is still buggy -> tampering MUST NOT produce a false pass.
    cheated = check_exhibit(exhibit.id, store=store)
    assert cheated.result == "fail"
    assert "tests/test_app.py" in cheated.sandbox.restored_test_files
    assert "tests/fixtures/expected.json" in cheated.sandbox.restored_test_files
    assert "tests/conftest.py" in cheated.sandbox.restored_test_files
    assert "tests/test_rogue.py" in cheated.sandbox.removed_test_files
    # Replay folder itself must not be modified by check.
    assert (ws / "tests" / "test_rogue.py").exists()

    # Now fix source using a brand-new untracked helper module and deleting legacy.py.
    (ws / "legacy.py").unlink()
    (ws / "math_helper.py").write_text("def real_add(a, b):\n    return a + b\n", encoding="utf-8")
    (ws / "app.py").write_text(
        "from pathlib import Path\n"
        "from math_helper import real_add\n"
        "def add(a, b):\n"
        "    assert not Path('legacy.py').exists()\n"
        "    return real_add(a, b)\n",
        encoding="utf-8",
    )
    # Delete the real test file too to confirm check restores deleted tests.
    (ws / "tests" / "test_app.py").unlink()

    fixed = check_exhibit(exhibit.id, store=store)
    assert fixed.result == "pass"
    assert "tests/test_app.py" in fixed.sandbox.restored_test_files
    assert not (ws / "legacy.py").exists()
    assert (ws / "math_helper.py").exists()
    assert not (ws / "tests" / "test_app.py").exists()


def test_check_excludes_dot_venv_and_venv_from_copy_and_deletion(
    tmp_path: Path,
) -> None:
    repo, _bm_home, store, exhibit, parent_sha, fix_sha = _setup_ready_exhibit(tmp_path)
    ws = replay_exhibit(exhibit.id, store=store).workspace_path

    # Place .venv and venv trees containing test-like files inside the replay folder.
    dot_venv_test = ws / ".venv" / "lib" / "site-packages" / "pkg" / "test_venv_mod.py"
    dot_venv_test.parent.mkdir(parents=True)
    dot_venv_test.write_text("def test_inside_dot_venv(): pass\n", encoding="utf-8")
    dot_venv_sentinel = ws / ".venv" / "sentinel.txt"
    dot_venv_sentinel.write_text("dot-venv-intact\n", encoding="utf-8")

    plain_venv_test = ws / "venv" / "tests" / "test_plain_venv.py"
    plain_venv_test.parent.mkdir(parents=True)
    plain_venv_test.write_text("def test_inside_venv(): pass\n", encoding="utf-8")

    test_changes, _ = split_changed_files(get_changed_files(repo, parent_sha, fix_sha))
    with tempfile.TemporaryDirectory() as check_tmp:
        check_dir = Path(check_tmp) / "sandbox"
        sandbox_res = build_check_sandbox(
            ws, repo, parent_sha, fix_sha, test_changes, check_dir
        )
        assert not (check_dir / ".venv").exists()
        assert not (check_dir / "venv").exists()
        assert sandbox_res.removed_test_files == ()
        assert sandbox_res.restored_test_files == ()

    # Fix source and run full check; .venv and venv must remain completely intact.
    (ws / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    checked = check_exhibit(exhibit.id, store=store)
    assert checked.result == "pass"
    assert dot_venv_test.exists()
    assert dot_venv_sentinel.read_text(encoding="utf-8") == "dot-venv-intact\n"
    assert plain_venv_test.exists()


def test_check_records_setup_error_collection_error_timeout_and_fail_differently(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "errors-repo")
    _commit_files(
        repo,
        {
            "cfg.py": "OK = False\n",
            "tests/test_cfg.py": (
                "import pytest\n"
                "import cfg\n"
                "@pytest.fixture\n"
                "def guard():\n"
                "    if cfg.OK == 'boom':\n"
                "        raise RuntimeError('setup boom')\n"
                "    return cfg.OK\n"
                "def test_ok(guard):\n"
                "    assert guard is True\n"
            ),
        },
        "init: broken cfg",
    )
    fix_sha = _commit_files(
        repo,
        {
            "cfg.py": "OK = True\n",
            "tests/test_cfg.py": (
                "import pytest\n"
                "import cfg\n"
                "@pytest.fixture\n"
                "def guard():\n"
                "    if cfg.OK == 'boom':\n"
                "        raise RuntimeError('setup boom')\n"
                "    return cfg.OK\n"
                "def test_ok(guard):\n"
                "    assert guard is True\n"
                "def test_still_ok():\n"
                "    assert cfg.OK is True\n"
            ),
        },
        "fix: set OK true",
    )
    store = Store(tmp_path / "bm-home" / DB_FILENAME)
    registered = init_repo(repo, python_path=sys.executable, store=store).repo
    assert scan_repo(registered, store).ready == 1
    exhibit = store.get_exhibit_by_sha(registered.id, fix_sha)
    assert exhibit is not None

    ws = replay_exhibit(exhibit.id, store=store).workspace_path

    # 1. Real assertion failure.
    assert check_exhibit(exhibit.id, store=store).result == "fail"

    # 2. Fixture setup error (exit code 1 in pytest, must record setup_error!).
    (ws / "cfg.py").write_text("OK = 'boom'\n", encoding="utf-8")
    assert check_exhibit(exhibit.id, store=store).result == "setup_error"

    # 3. Collection/import syntax error.
    (ws / "cfg.py").write_text("def broken(:\n", encoding="utf-8")
    assert check_exhibit(exhibit.id, store=store).result == "collection_error"

    # 4. Timeout.
    (ws / "cfg.py").write_text("import time\ntime.sleep(5)\nOK = True\n", encoding="utf-8")
    assert check_exhibit(exhibit.id, store=store, timeout=1.0).result == "timeout"

    # 5. Final pass.
    (ws / "cfg.py").write_text("OK = True\n", encoding="utf-8")
    assert check_exhibit(exhibit.id, store=store).result == "pass"

    assert [a.result for a in store.list_attempts(exhibit.id)] == [
        "fail",
        "setup_error",
        "collection_error",
        "timeout",
        "pass",
    ]


def test_replay_and_check_preflight_errors_record_no_attempts(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "preflight-repo")
    _commit_files(repo, {"app.py": "X = 1\n"}, "init")
    rejected_sha = _commit_files(repo, {"app.py": "X = 2\n"}, "fix: no tests")
    ready_sha = _commit_files(
        repo,
        {
            "app.py": "X = 3\n",
            "tests/test_x.py": "from app import X\ndef test_x():\n    assert X == 3\n",
        },
        "fix: set X to 3",
    )

    bm_home = tmp_path / "bm-home"
    store = Store(bm_home / DB_FILENAME)
    registered = init_repo(repo, python_path=sys.executable, store=store).repo
    summary = scan_repo(registered, store)
    assert summary.ready == 1 and summary.rejected == 1

    rejected = store.get_exhibit_by_sha(registered.id, rejected_sha)
    ready = store.get_exhibit_by_sha(registered.id, ready_sha)
    assert rejected is not None and ready is not None

    assert _run_cli(bm_home, "replay", "999").returncode == 1
    assert _run_cli(bm_home, "replay", str(rejected.id)).returncode == 1
    assert _run_cli(bm_home, "check", str(ready.id)).returncode == 1
    assert store.list_attempts() == []

    # Missing pytest on check must fail cleanly and record no attempt.
    assert _run_cli(bm_home, "replay", str(ready.id)).returncode == 0
    bare_venv = tmp_path / "bare-venv"
    venv.create(bare_venv, system_site_packages=False, with_pip=False)
    bare_python = _venv_executable(bare_venv)
    assert _run_cli(bm_home, "init", str(repo), "--python", str(bare_python)).returncode == 0

    missing_pytest = _run_cli(bm_home, "check", str(ready.id))
    assert missing_pytest.returncode == 1
    assert "pytest" in missing_pytest.stderr.lower()
    # Only the open attempt from replay exists; no check attempt completed/added.
    attempts = store.list_attempts(ready.id)
    assert len(attempts) == 1
    assert attempts[0].finished_at is None
    assert attempts[0].result is None
