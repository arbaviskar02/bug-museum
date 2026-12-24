"""Integration tests for Phase 2 scan and validation using throwaway Git repos."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import venv

from bugmuseum.git_reader import ChangedFile
from bugmuseum.services import init_repo, scan_repo, select_pytest_targets
from bugmuseum.store import DB_FILENAME, Store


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


def _venv_site_packages(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Lib" / "site-packages"
    lib_dir = venv_dir / "lib"
    candidates = sorted(lib_dir.glob("python*/site-packages"))
    assert candidates, f"Could not locate site-packages in {venv_dir}"
    return candidates[0]


def _make_system_site_venv(venv_dir: Path) -> tuple[Path, Path]:
    """Create a venv that can import the current runner's pytest without pip downloads."""
    import pytest as current_pytest

    venv.create(venv_dir, system_site_packages=True, with_pip=False)
    site_packages = _venv_site_packages(venv_dir)
    pytest_site = str(Path(current_pytest.__file__).resolve().parent.parent)
    (site_packages / "_test_runner_pytest.pth").write_text(
        pytest_site + "\n", encoding="utf-8"
    )
    return _venv_executable(venv_dir), site_packages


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


def test_select_pytest_targets_rules() -> None:
    assert select_pytest_targets(
        [
            ChangedFile("M", "tests/fixtures/data.json"),
            ChangedFile("M", "tests/test_app.py"),
            ChangedFile("A", "tests/math_test.py"),
            ChangedFile("M", "tests/conftest.py"),
            ChangedFile("D", "tests/test_deleted.py"),
        ]
    ) == ["tests/test_app.py", "tests/math_test.py"]

    assert select_pytest_targets(
        [ChangedFile("M", "tests/fixtures/data.json")]
    ) == ["tests"]

    assert select_pytest_targets(
        [ChangedFile("M", "pkg/tests/sub/helpers.py")]
    ) == ["pkg/tests"]

    assert select_pytest_targets([ChangedFile("M", "conftest.py")]) == ["."]
    assert select_pytest_targets([ChangedFile("D", "tests/test_gone.py")]) == []


def test_scan_validation_cases_and_idempotency(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "sample-repo")
    _commit_files(
        repo,
        {
            "app.py": (
                "def add(a, b):\n"
                "    return a - b\n"
                "def noop(x):\n"
                "    return x\n"
                "def sub(a, b):\n"
                "    return a * b\n"
            ),
            "tests/test_base.py": "def test_base():\n    assert True\n",
        },
        "init: base repo",
    )

    ready_sha = _commit_files(
        repo,
        {
            "app.py": (
                "def add(a, b):\n"
                "    return a + b\n"
                "def noop(x):\n"
                "    return x\n"
                "def sub(a, b):\n"
                "    return a * b\n"
            ),
            "tests/test_add.py": (
                "from app import add\n"
                "def test_add():\n"
                "    assert add(2, 3) == 5\n"
            ),
        },
        "fix: add instead of subtract",
    )

    no_tests_sha = _commit_files(
        repo,
        {
            "app.py": (
                "def add(a, b):\n"
                "    return a + b\n"
                "def noop(x):\n"
                "    return x\n"
                "def sub(a, b):\n"
                "    return a * b\n"
                "# note\n"
            )
        },
        "fix: source only change",
    )

    no_source_sha = _commit_files(
        repo,
        {"tests/test_extra.py": "def test_extra():\n    assert 1 == 1\n"},
        "fix: test only change",
    )

    already_passing_sha = _commit_files(
        repo,
        {
            "app.py": (
                "def add(a, b):\n"
                "    return a + b\n"
                "def noop(x):\n"
                "    return x\n"
                "def sub(a, b):\n"
                "    return a * b\n"
                "def mul(a, b):\n"
                "    return a * b\n"
            ),
            "tests/test_noop.py": "from app import noop\ndef test_noop():\n    assert noop(3) == 3\n",
        },
        "fix: already passing on parent",
    )

    still_failing_sha = _commit_files(
        repo,
        {
            "app.py": (
                "def add(a, b):\n"
                "    return a + b\n"
                "def noop(x):\n"
                "    return x\n"
                "def sub(a, b):\n"
                "    return a + b\n"
                "def mul(a, b):\n"
                "    return a * b\n"
            ),
            "tests/test_sub.py": "from app import sub\ndef test_sub():\n    assert sub(5, 2) == 3\n",
        },
        "fix: still failing on fix",
    )

    import_err_sha = _commit_files(
        repo,
        {
            "helper.py": "VALUE = 42\n",
            "tests/test_import_err.py": (
                "from helper import VALUE\n"
                "def test_value():\n"
                "    assert VALUE == 42\n"
            ),
        },
        "fix: missing module on parent causes import error",
    )

    store = Store(tmp_path / "bm-home" / DB_FILENAME)
    registered = init_repo(repo, python_path=sys.executable, store=store).repo

    summary = scan_repo(registered, store)
    assert summary.error is None
    assert summary.ready == 1
    assert summary.rejected == 5
    assert summary.skipped == 0

    by_sha = {
        ex.fix_sha: ex for ex, _ in store.list_exhibits()
    }
    assert by_sha[ready_sha].status == "ready"
    assert by_sha[ready_sha].reject_reason is None
    assert by_sha[no_tests_sha].status == "rejected"
    assert "no test files" in (by_sha[no_tests_sha].reject_reason or "").lower()
    assert by_sha[no_source_sha].status == "rejected"
    assert "no source files" in (by_sha[no_source_sha].reject_reason or "").lower()
    assert by_sha[already_passing_sha].status == "rejected"
    assert "already pass" in (by_sha[already_passing_sha].reject_reason or "").lower()
    assert by_sha[still_failing_sha].status == "rejected"
    assert "failed on fix" in (by_sha[still_failing_sha].reject_reason or "").lower()
    assert by_sha[import_err_sha].status == "rejected"
    assert "collection/import error" in (by_sha[import_err_sha].reject_reason or "").lower()

    # Scanning twice adds nothing and skips all existing commits.
    second = scan_repo(registered, store)
    assert second.ready == 0
    assert second.rejected == 0
    assert second.skipped == 6


def test_scan_rejects_fixture_setup_error_even_with_exit_code_1(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "setup-repo")
    _commit_files(repo, {"cfg.py": "READY = False\n"}, "init: cfg not ready")
    fix_sha = _commit_files(
        repo,
        {
            "cfg.py": "READY = True\n",
            "tests/test_setup.py": (
                "import pytest\n"
                "import cfg\n"
                "@pytest.fixture\n"
                "def ready_val():\n"
                "    if not cfg.READY:\n"
                "        raise RuntimeError('setup boom')\n"
                "    return True\n"
                "def test_ready(ready_val):\n"
                "    assert ready_val is True\n"
            ),
        },
        "fix: make fixture setup succeed",
    )

    store = Store(tmp_path / "bm-home" / DB_FILENAME)
    registered = init_repo(repo, python_path=sys.executable, store=store).repo
    summary = scan_repo(registered, store)
    assert summary.ready == 0
    assert summary.rejected == 1

    exhibit = store.get_exhibit_by_sha(registered.id, fix_sha)
    assert exhibit is not None
    assert exhibit.status == "rejected"
    assert "setup error" in (exhibit.reject_reason or "").lower()


def test_scan_rejects_hanging_tests_on_timeout(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "hang-repo")
    _commit_files(repo, {"app.py": "FAST = False\n"}, "init: slow")
    fix_sha = _commit_files(
        repo,
        {
            "app.py": "FAST = True\n",
            "tests/test_hang.py": (
                "import time\n"
                "import app\n"
                "def test_fast():\n"
                "    if not app.FAST:\n"
                "        time.sleep(5)\n"
                "    assert app.FAST\n"
            ),
        },
        "fix: stop hanging",
    )

    store = Store(tmp_path / "bm-home" / DB_FILENAME)
    registered = init_repo(repo, python_path=sys.executable, store=store).repo
    summary = scan_repo(registered, store, timeout=1.0)
    assert summary.ready == 0
    assert summary.rejected == 1

    exhibit = store.get_exhibit_by_sha(registered.id, fix_sha)
    assert exhibit is not None
    assert exhibit.status == "rejected"
    assert "timed out" in (exhibit.reject_reason or "").lower()


def test_scan_fix_changing_json_fixture_in_tests(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "fixture-repo")
    _commit_files(
        repo,
        {
            "app.py": "def greeting():\n    return 'helo'\n",
            "tests/fixtures/expected.json": json.dumps({"message": "helo"}),
            "tests/test_app.py": (
                "import json\n"
                "from pathlib import Path\n"
                "from app import greeting\n"
                "def test_greeting():\n"
                "    data = json.loads((Path(__file__).parent / 'fixtures' / 'expected.json').read_text(encoding='utf-8'))\n"
                "    assert greeting() == data['message']\n"
            ),
        },
        "init: typo in greeting and fixture",
    )
    fix_sha = _commit_files(
        repo,
        {
            "app.py": "def greeting():\n    return 'hello'\n",
            "tests/fixtures/expected.json": json.dumps({"message": "hello"}),
        },
        "fix: correct greeting spelling and fixture",
    )

    store = Store(tmp_path / "bm-home" / DB_FILENAME)
    registered = init_repo(repo, python_path=sys.executable, store=store).repo
    summary = scan_repo(registered, store)
    assert summary.error is None
    assert summary.ready == 1
    assert summary.rejected == 0

    exhibit = store.get_exhibit_by_sha(registered.id, fix_sha)
    assert exhibit is not None
    assert exhibit.status == "ready"
    assert exhibit.test_files == ("tests/fixtures/expected.json",)


def test_scan_isolates_snapshot_from_editable_pth_install(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "src-repo")
    _commit_files(
        repo,
        {"src/calc/__init__.py": "def double(n):\n    return n\n"},
        "init: buggy double",
    )
    fix_sha = _commit_files(
        repo,
        {
            "src/calc/__init__.py": "def double(n):\n    return n * 2\n",
            "tests/test_calc.py": (
                "import calc\n"
                "def test_double():\n"
                "    assert calc.double(4) == 8\n"
            ),
        },
        "fix: double should multiply by 2",
    )

    # Simulate an editable install pointing at the live, FIXED repo's src/.
    venv_python, site_packages = _make_system_site_venv(tmp_path / "repo-venv")
    (site_packages / "calc_editable.pth").write_text(
        str((repo / "src").resolve()) + "\n", encoding="utf-8"
    )

    store = Store(tmp_path / "bm-home" / DB_FILENAME)
    registered = init_repo(repo, python_path=venv_python, store=store).repo
    summary = scan_repo(registered, store)
    assert summary.error is None
    assert summary.ready == 1
    assert summary.rejected == 0

    exhibit = store.get_exhibit_by_sha(registered.id, fix_sha)
    assert exhibit is not None
    assert exhibit.status == "ready"


def test_scan_reports_missing_pytest_without_rejecting_commits(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "no-pytest-repo")
    _commit_files(repo, {"app.py": "x = 1\n"}, "init")
    _commit_files(
        repo,
        {
            "app.py": "x = 2\n",
            "tests/test_x.py": "from app import x\ndef test_x():\n    assert x == 2\n",
        },
        "fix: bump x",
    )

    # Isolated venv with NO system site packages and NO pip/pytest.
    bare_venv = tmp_path / "bare-venv"
    venv.create(bare_venv, system_site_packages=False, with_pip=False)
    bare_python = _venv_executable(bare_venv)

    bm_home = tmp_path / "bm-home"
    assert _run_cli(bm_home, "init", str(repo), "--python", str(bare_python)).returncode == 0

    proc = _run_cli(bm_home, "scan")
    assert proc.returncode == 1
    assert "pytest" in proc.stderr.lower()
    assert str(bare_python) in proc.stderr

    store = Store(bm_home / DB_FILENAME)
    assert store.list_exhibits() == []


def test_scan_retry_rejected_updates_in_place_and_preserves_ready_and_attempts(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "retry-repo")
    _commit_files(
        repo,
        {
            "app.py": "def mul(a, b):\n    return a + b\n",
            "needs_dep.py": "def answer():\n    return 0\n",
        },
        "init: buggy funcs",
    )
    ready_sha = _commit_files(
        repo,
        {
            "app.py": "def mul(a, b):\n    return a * b\n",
            "tests/test_mul.py": "from app import mul\ndef test_mul():\n    assert mul(2, 3) == 6\n",
        },
        "fix: multiply correctly",
    )
    retry_sha = _commit_files(
        repo,
        {
            "needs_dep.py": "def answer():\n    return 42\n",
            "tests/test_dep.py": (
                "import temp_retry_dep\n"
                "from needs_dep import answer\n"
                "def test_answer():\n"
                "    assert answer() == temp_retry_dep.EXPECTED\n"
            ),
        },
        "fix: return 42",
    )

    venv_python, site_packages = _make_system_site_venv(tmp_path / "retry-venv")
    bm_home = tmp_path / "bm-home"
    assert _run_cli(bm_home, "init", str(repo), "--python", str(venv_python)).returncode == 0

    # First scan: ready_sha succeeds, retry_sha is rejected due to missing temp_retry_dep.
    first_proc = _run_cli(bm_home, "scan")
    assert first_proc.returncode == 0
    assert "ready=1" in first_proc.stdout
    assert "rejected=1" in first_proc.stdout

    store = Store(bm_home / DB_FILENAME)
    registered = store.get_repo_by_path(str(repo.resolve()))
    assert registered is not None
    ready_before = store.get_exhibit_by_sha(registered.id, ready_sha)
    rejected_before = store.get_exhibit_by_sha(registered.id, retry_sha)
    assert ready_before is not None and ready_before.status == "ready"
    assert rejected_before is not None and rejected_before.status == "rejected"

    # Seed an attempt row on ready_before to verify --retry-rejected never touches it.
    with closing(sqlite3.connect(bm_home / DB_FILENAME)) as conn:
        with conn:
            conn.execute(
                """
                INSERT INTO attempts (exhibit_id, started_at, finished_at, result, seen_solution)
                VALUES (?, ?, ?, ?, ?)
                """,
                (ready_before.id, "2026-12-24T00:00:00+00:00", "2026-12-24T00:01:00+00:00", "pass", 0),
            )

    # Install the missing dependency into the repo's venv.
    (site_packages / "temp_retry_dep.py").write_text("EXPECTED = 42\n", encoding="utf-8")

    # Plain scan skips the rejected commit.
    skip_proc = _run_cli(bm_home, "scan")
    assert skip_proc.returncode == 0
    assert "skipped=2" in skip_proc.stdout
    assert store.get_exhibit_by_sha(registered.id, retry_sha).status == "rejected"

    # scan --retry-rejected revalidates in place and flips it to ready with the same id.
    retry_proc = _run_cli(bm_home, "scan", "--retry-rejected")
    assert retry_proc.returncode == 0
    assert "retried_ready=1" in retry_proc.stdout

    ready_after = store.get_exhibit_by_sha(registered.id, ready_sha)
    retried_after = store.get_exhibit_by_sha(registered.id, retry_sha)
    assert ready_after == ready_before
    assert retried_after is not None
    assert retried_after.id == rejected_before.id
    assert retried_after.status == "ready"
    assert retried_after.reject_reason is None

    with closing(sqlite3.connect(bm_home / DB_FILENAME)) as conn:
        attempts = conn.execute(
            "SELECT exhibit_id, started_at, finished_at, result, seen_solution FROM attempts"
        ).fetchall()
    assert attempts == [
        (ready_before.id, "2026-12-24T00:00:00+00:00", "2026-12-24T00:01:00+00:00", "pass", 0)
    ]

    list_proc = _run_cli(bm_home, "list")
    assert list_proc.returncode == 0
    assert "ready" in list_proc.stdout
    assert "fix: return 42" in list_proc.stdout
