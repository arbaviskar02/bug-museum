"""Tests for bugmuseum.git_reader."""

from pathlib import Path
import subprocess

from bugmuseum.git_reader import (
    get_changed_files,
    is_pytest_test_module,
    is_test_file,
    list_fix_commits,
    read_blob,
    split_changed_files,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    return repo


def _commit_file(repo: Path, rel_path: str, content: str, message: str) -> str:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def test_list_fix_commits_skips_root_non_fix_and_merges(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    # Root commit starting with fix: must be skipped.
    _commit_file(repo, "app.py", "x = 1\n", "fix: initial root commit")
    _commit_file(repo, "README.md", "hello\n", "docs: add readme")
    fix1 = _commit_file(repo, "app.py", "x = 2\n", "fix: update value")

    _git(repo, "checkout", "-b", "side")
    _commit_file(repo, "side.txt", "side\n", "feat: side change")
    _git(repo, "checkout", "main")
    _commit_file(repo, "main.txt", "main\n", "feat: main change")
    _git(repo, "merge", "--no-ff", "side", "-m", "fix: merge side branch")

    commits = list_fix_commits(repo)
    assert [c.sha for c in commits] == [fix1]
    assert commits[0].title == "fix: update value"


def test_changed_files_handles_spaces_unicode_and_renames(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _commit_file(repo, "src/old file.py", "a = 1\n", "init")
    parent = _git(repo, "rev-parse", "HEAD")

    _git(repo, "mv", "src/old file.py", "src/new café.py")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_space name.py").write_text("def test_ok(): pass\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "fix: rename with space and unicode")
    fix = _git(repo, "rev-parse", "HEAD")

    changes = get_changed_files(repo, parent, fix)
    by_path = {c.path: c.status for c in changes}
    assert by_path["src/old file.py"] == "D"
    assert by_path["src/new café.py"] == "A"
    assert by_path["tests/test_space name.py"] == "A"

    raw = read_blob(repo, fix, "src/new café.py")
    assert raw == b"a = 1\n" or raw == b"a = 1\r\n"


def test_is_test_file_and_split() -> None:
    assert is_test_file("tests/test_app.py")
    assert is_test_file("tests/fixtures/expected.json")
    assert is_test_file("pkg/tests/helpers.py")
    assert is_test_file("conftest.py")
    assert is_test_file("pkg/test_math.py")
    assert is_test_file("pkg/math_test.py")
    assert not is_test_file("src/app.py")
    assert not is_test_file("src/testing_utils.py")
    assert not is_test_file("src/tests.py")

    assert is_pytest_test_module("tests/test_app.py")
    assert is_pytest_test_module("pkg/math_test.py")
    assert not is_pytest_test_module("tests/conftest.py")
    assert not is_pytest_test_module("tests/fixtures/expected.json")
    assert not is_pytest_test_module("tests/helpers.py")

    changes = [
        type("C", (), {"status": "M", "path": "src/app.py"})(),
        type("C", (), {"status": "M", "path": "tests/fixtures/expected.json"})(),
        type("C", (), {"status": "M", "path": "conftest.py"})(),
    ]
    tests, sources = split_changed_files(changes)
    assert [c.path for c in tests] == ["tests/fixtures/expected.json", "conftest.py"]
    assert [c.path for c in sources] == ["src/app.py"]
