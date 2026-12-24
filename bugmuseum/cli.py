"""Command-line interface for Bug Museum (no business logic)."""

import argparse
from collections.abc import Sequence
from pathlib import Path
import sys

from bugmuseum.services import (
    BugMuseumError,
    check_exhibit,
    init_repo,
    list_overview,
    replay_exhibit,
    scan_all,
)


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level argparse parser."""
    parser = argparse.ArgumentParser(
        prog="bugmuseum",
        description="Turn past Git bug fixes into offline pytest practice exercises.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser(
        "init",
        help="Register a repository and its Python interpreter.",
    )
    init_parser.add_argument("repo", help="Path to the Git repository.")
    init_parser.add_argument(
        "--python",
        dest="python_path",
        default=None,
        help="Path to the Python interpreter for this repository.",
    )

    scan_parser = subparsers.add_parser(
        "scan",
        help="Find and validate fix: commits in registered repositories.",
    )
    scan_parser.add_argument(
        "--retry-rejected",
        action="store_true",
        help="Revalidate previously rejected commits in place.",
    )

    subparsers.add_parser(
        "list",
        help="Show registered repositories, exhibits, status, and what is due.",
    )

    replay_parser = subparsers.add_parser(
        "replay",
        help="Create a fresh exercise folder for an exhibit.",
    )
    replay_parser.add_argument("exhibit_id", type=int, help="Exhibit ID to replay.")

    check_parser = subparsers.add_parser(
        "check",
        help="Run the original tests against the latest replay run and record the result.",
    )
    check_parser.add_argument("exhibit_id", type=int, help="Exhibit ID to check.")

    return parser


def _print_init_result(result) -> None:
    verb = "Updated" if result.action == "updated" else "Registered"
    print(f"{verb} repo #{result.repo.id}: {result.repo.path}")
    print(f"Python: {result.repo.python_path} ({result.python_source})")


def _print_scan_summaries(summaries) -> bool:
    if not summaries:
        print(
            "No repositories registered. "
            "Run 'bugmuseum init <repo>' to register one."
        )
        return False

    had_error = False
    for summary in summaries:
        repo_name = Path(summary.repo.path).name or summary.repo.path
        if summary.error is not None:
            had_error = True
            print(f"Error scanning {repo_name}: {summary.error}", file=sys.stderr)
            continue
        parts = [
            f"ready={summary.ready}",
            f"rejected={summary.rejected}",
            f"skipped={summary.skipped}",
        ]
        if summary.retried_ready or summary.retried_rejected:
            parts.append(
                f"retried_ready={summary.retried_ready}"
                f" retried_rejected={summary.retried_rejected}"
            )
        print(f"Scanned {repo_name}: " + ", ".join(parts))
    return had_error


def _print_list_overview(overview) -> None:
    if not overview.repos:
        print(
            "No repositories registered. "
            "Run 'bugmuseum init <repo>' to register one."
        )
    else:
        print("Registered repositories:")
        for repo in overview.repos:
            print(f"  #{repo.id}  {repo.path}  (python: {repo.python_path})")

    if not overview.exhibits:
        print("No exhibits yet.")
    else:
        print("Exhibits:")
        print(f"  {'ID':<4} {'REPO':<20} {'STATUS':<10} {'DUE':<6} TITLE")
        for exhibit, repo_path in overview.exhibits:
            repo_name = Path(repo_path).name or repo_path
            due = "-"
            title = exhibit.title
            if exhibit.status == "rejected" and exhibit.reject_reason:
                title = f"{title} ({exhibit.reject_reason})"
            print(
                f"  {exhibit.id:<4} {repo_name:<20} {exhibit.status:<10} "
                f"{due:<6} {title}"
            )


def _print_replay_result(result) -> None:
    print(
        f"Created replay workspace for exhibit #{result.exhibit.id} "
        f"(run-{result.run_number}): {result.workspace_path}"
    )
    print(
        f"Edit source files there, then run 'bugmuseum check {result.exhibit.id}'."
    )


def _print_check_result(result) -> None:
    print(
        f"Checked exhibit #{result.exhibit.id} "
        f"(run-{result.run.number}): {result.run.path}"
    )
    if result.sandbox.restored_test_files:
        print(
            "Restored test/support files: "
            + ", ".join(result.sandbox.restored_test_files)
        )
    if result.sandbox.removed_test_files:
        print(
            "Removed extra test/support files: "
            + ", ".join(result.sandbox.removed_test_files)
        )

    rr = result.run_result
    print(
        f"Result: {result.result} "
        f"(passed={rr.passed}, failed={rr.failed}, "
        f"setup_errors={rr.setup_errors}, collection_errors={rr.collection_errors})"
    )
    if result.already_passed and not result.attempt_recorded:
        print("Note: this run already has a recorded pass; no new attempt was recorded.")
    if result.result != "pass":
        if result.detail:
            print(f"Reason: {result.detail}")
        if rr.output:
            print(rr.output)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the `bugmuseum` CLI."""
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "init":
            result = init_repo(args.repo, python_path=args.python_path)
            _print_init_result(result)
        elif args.command == "scan":
            summaries = scan_all(retry_rejected=args.retry_rejected)
            if _print_scan_summaries(summaries):
                return 1
        elif args.command == "list":
            overview = list_overview()
            _print_list_overview(overview)
        elif args.command == "replay":
            result = replay_exhibit(args.exhibit_id)
            _print_replay_result(result)
        elif args.command == "check":
            result = check_exhibit(args.exhibit_id)
            _print_check_result(result)
            if result.result != "pass":
                return 1
        else:
            parser.error(f"Unknown command: {args.command}")
    except BugMuseumError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
