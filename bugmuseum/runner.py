"""Pytest runner for Bug Museum with isolation and structured outcome reporting."""

import json
import os
from pathlib import Path
import subprocess
import tempfile

from bugmuseum.models import RunResult

DEFAULT_TEST_TIMEOUT_SECONDS = 60
PYTEST_PROBE_TIMEOUT_SECONDS = 10
_PYTEST_PROBE_SENTINEL = "BUGMUSEUM_PYTEST_OK"
_MAX_OUTPUT_CHARS = 4000

_RUNNER_BOOTSTRAP = r"""
import json
import os
from pathlib import Path
import site
import sys

def _norm(p):
    return os.path.normcase(os.path.realpath(p))

def _is_under(path_str, root_str):
    try:
        p = _norm(path_str)
        r = _norm(root_str)
        return os.path.commonpath([p, r]) == r
    except ValueError:
        return False

def _write_report(report_path, payload):
    Path(report_path).write_text(json.dumps(payload), encoding="utf-8")

def main():
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    snapshot_dir = config["snapshot_dir"]
    live_repo_path = config["live_repo_path"]
    targets = config["targets"]
    report_path = config["report_path"]

    excluded_roots = [
        snapshot_dir,
        sys.prefix,
        sys.exec_prefix,
        sys.base_prefix,
    ]
    if hasattr(site, "getsitepackages"):
        try:
            excluded_roots.extend(site.getsitepackages())
        except Exception:
            pass
    if hasattr(site, "getusersitepackages"):
        try:
            excluded_roots.append(site.getusersitepackages())
        except Exception:
            pass

    def is_leaked(path_str):
        if not path_str:
            return False
        if not _is_under(path_str, live_repo_path):
            return False
        return not any(_is_under(path_str, ex) for ex in excluded_roots if ex)

    # Filter live repo paths from sys.path while keeping venv site-packages intact.
    cleaned_sys_path = []
    for entry in sys.path:
        if entry == "":
            cleaned_sys_path.append(entry)
            continue
        if is_leaked(entry):
            continue
        cleaned_sys_path.append(entry)

    snapshot_entries = []
    snapshot_src = os.path.join(snapshot_dir, "src")
    if os.path.isdir(snapshot_src):
        snapshot_entries.append(snapshot_src)
    snapshot_entries.append(snapshot_dir)

    final_sys_path = list(snapshot_entries)
    seen = {_norm(p) for p in snapshot_entries}
    for entry in cleaned_sys_path:
        if entry == "":
            continue
        norm_entry = _norm(entry)
        if norm_entry not in seen:
            seen.add(norm_entry)
            final_sys_path.append(entry)
    sys.path[:] = final_sys_path

    try:
        import pytest
    except Exception as exc:
        _write_report(report_path, {"error": f"pytest import failed: {exc}"})
        return 1

    class BugMuseumCollector:
        def __init__(self):
            self.collected = 0
            self.passed = 0
            self.failed = 0
            self.collection_errors = 0
            self.setup_errors = 0
            self.teardown_errors = 0

        def pytest_collectreport(self, report):
            if report.failed:
                self.collection_errors += 1

        def pytest_collection_finish(self, session):
            self.collected = len(session.items)

        def pytest_runtest_logreport(self, report):
            if report.when == "setup" and report.failed:
                self.setup_errors += 1
            elif report.when == "call":
                if report.passed:
                    self.passed += 1
                elif report.failed:
                    self.failed += 1
            elif report.when == "teardown" and report.failed:
                self.teardown_errors += 1

    collector = BugMuseumCollector()
    exit_code = int(pytest.main(["-p", "no:cacheprovider", *targets], plugins=[collector]))

    leaked = set()
    for mod in list(sys.modules.values()):
        mod_file = getattr(mod, "__file__", None)
        if isinstance(mod_file, str) and is_leaked(mod_file):
            leaked.add(mod_file)

    _write_report(
        report_path,
        {
            "exit_code": exit_code,
            "collected": collector.collected,
            "passed": collector.passed,
            "failed": collector.failed,
            "collection_errors": collector.collection_errors,
            "setup_errors": collector.setup_errors,
            "teardown_errors": collector.teardown_errors,
            "leaked_imports": sorted(leaked),
            "error": None,
        },
    )
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
"""


def _truncate_output(stdout: str, stderr: str) -> str:
    combined = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
    if len(combined) <= _MAX_OUTPUT_CHARS:
        return combined
    return combined[-_MAX_OUTPUT_CHARS:]


def _is_under_path(path_str: str, root_str: str) -> bool:
    try:
        p = os.path.normcase(os.path.realpath(path_str))
        r = os.path.normcase(os.path.realpath(root_str))
        return os.path.commonpath([p, r]) == r
    except ValueError:
        return False


def _build_env(
    snapshot_dir: Path,
    live_repo_path: Path,
    python_path: str,
) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    # Keep any venv directory inside the repo if the configured interpreter lives in bin/Scripts.
    python_parent = Path(python_path).parent
    venv_dir = (
        str(python_parent.parent)
        if python_parent.name.lower() in {"bin", "scripts"}
        else None
    )
    snapshot_entries: list[str] = []
    snapshot_src = snapshot_dir / "src"
    if snapshot_src.is_dir():
        snapshot_entries.append(str(snapshot_src))
    snapshot_entries.append(str(snapshot_dir))

    preserved: list[str] = []
    existing_pythonpath = env.get("PYTHONPATH", "")
    if existing_pythonpath:
        for entry in existing_pythonpath.split(os.pathsep):
            if not entry:
                continue
            if _is_under_path(entry, str(live_repo_path)) and not (
                venv_dir is not None and _is_under_path(entry, venv_dir)
            ):
                continue
            preserved.append(entry)

    env["PYTHONPATH"] = os.pathsep.join(snapshot_entries + preserved)
    return env


def check_pytest_available(
    python_path: str,
    timeout: float = PYTEST_PROBE_TIMEOUT_SECONDS,
) -> str | None:
    """Return None if `python_path` can import pytest, else an error message."""
    try:
        proc = subprocess.run(
            [python_path, "-c", f"import pytest; print('{_PYTEST_PROBE_SENTINEL}')"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"Timed out checking pytest in {python_path} after {timeout}s."
    except OSError as exc:
        return f"Could not run Python interpreter {python_path} ({exc})."

    if proc.returncode != 0 or _PYTEST_PROBE_SENTINEL not in proc.stdout.splitlines():
        return (
            f"pytest is not available in {python_path}. "
            "Install pytest in that environment or update it with "
            "'bugmuseum init <repo> --python <path>'."
        )
    return None


def run_pytest(
    python_path: str,
    snapshot_dir: str | Path,
    targets: list[str],
    live_repo_path: str | Path,
    timeout: float = DEFAULT_TEST_TIMEOUT_SECONDS,
) -> RunResult:
    """Run pytest on `targets` inside `snapshot_dir` using `python_path`."""
    snapshot = Path(snapshot_dir).resolve()
    live_repo = Path(live_repo_path).resolve()
    env = _build_env(snapshot, live_repo, python_path)

    with tempfile.TemporaryDirectory() as meta_tmp:
        config_path = Path(meta_tmp) / "config.json"
        report_path = Path(meta_tmp) / "report.json"
        config_path.write_text(
            json.dumps(
                {
                    "snapshot_dir": str(snapshot),
                    "live_repo_path": str(live_repo),
                    "targets": targets,
                    "report_path": str(report_path),
                }
            ),
            encoding="utf-8",
        )

        try:
            proc = subprocess.run(
                [python_path, "-c", _RUNNER_BOOTSTRAP, str(config_path)],
                cwd=snapshot,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout if isinstance(exc.stdout, str) else ""
            err = exc.stderr if isinstance(exc.stderr, str) else ""
            return RunResult(
                exit_code=None,
                timed_out=True,
                output=_truncate_output(out, err),
                error=f"timed out after {timeout}s",
            )
        except OSError as exc:
            return RunResult(
                exit_code=None,
                error=f"could not run interpreter: {exc}",
            )

        output = _truncate_output(proc.stdout, proc.stderr)
        if not report_path.exists():
            return RunResult(
                exit_code=proc.returncode,
                output=output,
                error=f"pytest runner exited without writing a report (exit {proc.returncode})",
            )

        try:
            data = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return RunResult(
                exit_code=proc.returncode,
                output=output,
                error=f"invalid runner report: {exc}",
            )

        return RunResult(
            exit_code=data.get("exit_code"),
            collected=int(data.get("collected", 0)),
            passed=int(data.get("passed", 0)),
            failed=int(data.get("failed", 0)),
            collection_errors=int(data.get("collection_errors", 0)),
            setup_errors=int(data.get("setup_errors", 0)),
            teardown_errors=int(data.get("teardown_errors", 0)),
            timed_out=False,
            leaked_imports=tuple(data.get("leaked_imports", ())),
            output=output,
            error=data.get("error"),
        )
