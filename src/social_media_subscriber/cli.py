"""Secret-safe Typer commands for collection, verification, and publication."""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Never, TypedDict, cast

import typer
from pydantic import SecretStr, ValidationError

from social_media_subscriber.application.collect import (
    CollectionRequest,
)
from social_media_subscriber.application.post_deletion import (
    PostDeletionInputError,
)
from social_media_subscriber.application.results import (
    CollectionExitCode,
    CollectionResult,
    aborted_result,
)
from social_media_subscriber.application.x_media_backfill import (
    XMediaBackfillCommand,
    XMediaBackfillInputError,
)
from social_media_subscriber.cli_application import (
    DIST_BRANCH,
    CliApplication,
    DefaultCliApplication,
    PostDeletionCliApplication,
    PostDeletionCommand,
    PublicationCommand,
    XMediaCliApplication,
)
from social_media_subscriber.cli_logging import log_exception
from social_media_subscriber.publishing.git import (
    InvalidPublicationError,
    Published,
    StalePublicationError,
    Unchanged,
)
from social_media_subscriber.publishing.process import (
    GitCommandError,
)
from social_media_subscriber.service.local import (
    UnfinishedRefreshError,
    refresh_local,
)
from social_media_subscriber.service.scheduler import ServiceSettings, serve
from social_media_subscriber.settings import Settings
from social_media_subscriber.storage.repository import (
    SnapshotIntegrityError,
)


class _CollectReport(TypedDict):
    candidate_change: str
    command: str
    digest: str | None
    exit_code: int
    failed_account_ids: list[str]
    failed_accounts: int
    succeeded_accounts: int


_DATA_DIRECTORY = Path("/data")
_SERVICE_DIRECTORY = Path("/state")


class _SnapshotReport(TypedDict):
    account_count: int
    command: str
    digest: str | None
    exit_code: int
    post_count: int


class _PublishReport(TypedDict):
    command: str
    exit_code: int
    result: str
    sha: str


class _XMediaBackfillReport(TypedDict):
    command: str
    digest: str | None
    eligible_posts: int
    enriched_posts: int
    exit_code: int
    media_items: int
    missed_posts: int
    scanned_posts: int


class _DeletePostReport(TypedDict):
    account_count: int
    command: str
    digest: str | None
    exit_code: int
    post_count: int
    removed_media_entries: int
    removed_media_files: int
    removed_post_ids: list[str]


class _FailureReport(TypedDict):
    command: str
    error_category: str
    exit_code: int


type _MachineReport = (
    _CollectReport
    | _SnapshotReport
    | _PublishReport
    | _XMediaBackfillReport
    | _DeletePostReport
    | _FailureReport
)

_EXIT_BUSY = 75


def _emit(report: _MachineReport, summary: str) -> None:
    typer.echo(summary, err=True)
    typer.echo(json.dumps(report, sort_keys=True, separators=(",", ":")))


def _parse_window(
    start: str | None, end: str | None
) -> tuple[date | None, date | None]:
    if (start is None) != (end is None):
        raise CliInputError
    if start is None or end is None:
        return None, None
    try:
        parsed_start = date.fromisoformat(start)
        parsed_end = date.fromisoformat(end)
    except ValueError:
        raise CliInputError from None
    if parsed_start.isoformat() != start or parsed_end.isoformat() != end:
        raise CliInputError
    if parsed_start > parsed_end:
        raise CliInputError
    return parsed_start, parsed_end


def _collect_report(
    result: CollectionResult,
) -> _CollectReport:
    return {
        "candidate_change": result.candidate_change.value,
        "command": "collect",
        "digest": result.digest,
        "exit_code": int(result.exit_code),
        "failed_account_ids": [str(item) for item in result.failed_account_ids],
        "failed_accounts": result.failed_accounts,
        "succeeded_accounts": result.succeeded_accounts,
    }


class CliInputError(Exception):
    """Reject malformed CLI input without rendering its raw value."""


def _input_failure() -> Never:
    result = aborted_result(CollectionExitCode.INPUT)
    _emit(
        _collect_report(result), "Collection rejected: invalid input or configuration"
    )
    raise typer.Exit(int(result.exit_code))


def create_app(application: CliApplication | None = None) -> typer.Typer:
    """Create an isolated Typer application around one concrete application seam."""
    service = DefaultCliApplication() if application is None else application
    app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)
    _register_collect(app, service)
    _register_x_media_backfill(app, cast("XMediaCliApplication", service))
    _register_post_deletion(app, cast("PostDeletionCliApplication", service))
    _register_verification(app, service)
    _register_publication(app, service)
    _register_local(app)
    return app


def _register_local(app: typer.Typer) -> None:
    @app.command("refresh-local")
    def local_command(
        snapshot: Annotated[Path, typer.Option("--snapshot")] = _DATA_DIRECTORY,
        state_dir: Annotated[Path, typer.Option("--state-dir")] = _SERVICE_DIRECTORY,
    ) -> None:
        try:
            settings = Settings(
                accounts=SecretStr(os.environ.get("ACCOUNTS", "")),
                sources=SecretStr(os.environ.get("SOURCES", "")),
            )
            result = refresh_local(snapshot, state_dir, settings)
        except Exception as error:  # noqa: BLE001 - redact provider and filesystem errors
            log_exception(error)
            raise typer.Exit(5) from None
        if result is None:
            typer.echo('{"command":"refresh-local","result":"skipped"}')
            raise typer.Exit(75)
        _emit(_collect_report(result), "Local refresh complete")
        raise typer.Exit(int(result.exit_code))

    @app.command("serve")
    def serve_command(
        snapshot: Annotated[Path, typer.Option("--snapshot")] = _DATA_DIRECTORY,
        state_dir: Annotated[Path, typer.Option("--state-dir")] = _SERVICE_DIRECTORY,
    ) -> None:
        try:
            serve(ServiceSettings(), snapshot, state_dir)
        except Exception as error:  # noqa: BLE001 - no configuration values in errors
            log_exception(error)
            raise typer.Exit(2) from None

    _ = local_command, serve_command


def _register_x_media_backfill(app: typer.Typer, service: XMediaCliApplication) -> None:
    @app.command("enrich-x-media")
    def enrich_x_media_command(
        snapshot: Annotated[Path, typer.Option("--snapshot")],
        output: Annotated[Path, typer.Option("--output")],
    ) -> None:
        try:
            result = service.enrich_x_media(XMediaBackfillCommand(snapshot, output))
        except XMediaBackfillInputError:
            _emit(
                {
                    "command": "enrich-x-media",
                    "error_category": "input",
                    "exit_code": int(CollectionExitCode.INPUT),
                },
                "X media enrichment rejected: invalid input",
            )
            raise typer.Exit(int(CollectionExitCode.INPUT)) from None
        except SnapshotIntegrityError:
            _emit(
                {
                    "command": "enrich-x-media",
                    "error_category": "integrity",
                    "exit_code": int(CollectionExitCode.INTEGRITY),
                },
                "X media enrichment failed: integrity",
            )
            raise typer.Exit(int(CollectionExitCode.INTEGRITY)) from None
        except Exception as error:  # noqa: BLE001, BROAD_EXCEPT_OK
            log_exception(error)
            _emit(
                {
                    "command": "enrich-x-media",
                    "error_category": "integrity",
                    "exit_code": int(CollectionExitCode.INTEGRITY),
                },
                "X media enrichment failed: integrity",
            )
            raise typer.Exit(int(CollectionExitCode.INTEGRITY)) from None
        _emit(
            {
                "command": "enrich-x-media",
                "digest": result.digest,
                "eligible_posts": result.eligible_posts,
                "enriched_posts": result.enriched_posts,
                "exit_code": 0,
                "media_items": result.media_items,
                "missed_posts": result.missed_posts,
                "scanned_posts": result.scanned_posts,
            },
            (
                "X media enrichment complete: "
                f"enriched={result.enriched_posts}; missed={result.missed_posts}"
            ),
        )

    _ = enrich_x_media_command


def _delete_failure(category: str, exit_code: int, summary: str) -> Never:
    _emit(
        {"command": "delete-post", "error_category": category, "exit_code": exit_code},
        summary,
    )
    raise typer.Exit(exit_code)


def _register_post_deletion(
    app: typer.Typer, service: PostDeletionCliApplication
) -> None:
    @app.command("delete-post")
    def delete_post_command(
        posts: Annotated[list[str], typer.Argument(metavar="POST_ID_OR_URL...")],
        snapshot: Annotated[Path, typer.Option("--snapshot")] = _DATA_DIRECTORY,
        output: Annotated[Path | None, typer.Option("--output")] = None,
        state_dir: Annotated[Path | None, typer.Option("--state-dir")] = None,
    ) -> None:
        """Remove posts deleted on LinkedIn or X, with their media and retries.

        Use --output to write a new candidate for publish-dist, or --state-dir
        to update a local snapshot in place under the refresh lock.
        """
        if (output is None) == (state_dir is None):
            _delete_failure(
                "input", 2, "Post deletion rejected: use either --output or --state-dir"
            )
        try:
            result = service.delete_posts(
                PostDeletionCommand(snapshot, tuple(posts), output, state_dir)
            )
        except PostDeletionInputError as error:
            positions = ",".join(str(item) for item in error.unmatched_positions)
            detail = f"; unmatched argument(s): {positions}" if positions else ""
            _delete_failure(
                "input", 2, f"Post deletion rejected: {error.category}{detail}"
            )
        except UnfinishedRefreshError:
            _delete_failure(
                "busy",
                _EXIT_BUSY,
                "Post deletion skipped: run refresh-local to finish saved media work",
            )
        except SnapshotIntegrityError:
            _delete_failure("integrity", 5, "Post deletion failed: integrity")
        except Exception as error:  # noqa: BLE001, BROAD_EXCEPT_OK
            log_exception(error)
            _delete_failure("integrity", 5, "Post deletion failed: integrity")
        if result is None:
            _delete_failure(
                "busy",
                _EXIT_BUSY,
                "Post deletion skipped: another worker holds the lock",
            )
        summary = result.summary
        _emit(
            {
                "account_count": summary.account_count,
                "command": "delete-post",
                "digest": summary.digest,
                "exit_code": 0,
                "post_count": summary.post_count,
                "removed_media_entries": result.media_entries,
                "removed_media_files": result.media_files,
                "removed_post_ids": list(result.post_ids),
            },
            f"Post deletion complete: removed={len(result.post_ids)}",
        )

    _ = delete_post_command


def _register_collect(app: typer.Typer, service: CliApplication) -> None:
    @app.command("collect")
    def collect_command(
        previous_snapshot: Annotated[Path, typer.Option("--previous-snapshot")],
        output: Annotated[Path, typer.Option("--output")],
        start_date: Annotated[str | None, typer.Option("--start-date")] = None,
        end_date: Annotated[str | None, typer.Option("--end-date")] = None,
    ) -> None:
        try:
            raw_accounts = os.environ.get("ACCOUNTS")
            raw_sources = os.environ.get("SOURCES")
            if raw_accounts is None or raw_sources is None:
                _input_failure()
            settings = Settings(
                accounts=SecretStr(raw_accounts),
                sources=SecretStr(raw_sources),
            )
            if not settings.accounts.get_secret_value().strip():
                _input_failure()
            if not settings.sources.get_secret_value().strip():
                _input_failure()
            start, end = _parse_window(start_date, end_date)
        except (CliInputError, ValidationError):
            _input_failure()
        request = CollectionRequest(
            settings,
            previous_snapshot,
            output,
            datetime.now(UTC),
            start,
            end,
        )
        try:
            result = service.collect(request)
        except Exception as error:  # noqa: BLE001, BROAD_EXCEPT_OK
            log_exception(error)
            result = aborted_result(CollectionExitCode.INTEGRITY)
        outcome = f"Collection complete: {result.candidate_change.value}"
        counts = (
            f"succeeded={result.succeeded_accounts}; failed={result.failed_accounts}"
        )
        _emit(_collect_report(result), f"{outcome}; {counts}")
        raise typer.Exit(int(result.exit_code))

    _ = collect_command


def _register_verification(app: typer.Typer, service: CliApplication) -> None:
    @app.command("verify-snapshot")
    def verify_snapshot_command(snapshot: Annotated[Path, typer.Argument()]) -> None:
        try:
            summary = service.verify(snapshot)
        except SnapshotIntegrityError:
            _emit(
                {
                    "command": "verify-snapshot",
                    "error_category": "integrity",
                    "exit_code": int(CollectionExitCode.INTEGRITY),
                },
                "Snapshot verification failed: integrity",
            )
            raise typer.Exit(int(CollectionExitCode.INTEGRITY)) from None
        except Exception as error:  # noqa: BLE001, BROAD_EXCEPT_OK
            log_exception(error)
            raise typer.Exit(int(CollectionExitCode.INTEGRITY)) from None
        _emit(
            {
                "account_count": summary.account_count,
                "command": "verify-snapshot",
                "digest": summary.digest,
                "exit_code": 0,
                "post_count": summary.post_count,
            },
            "Snapshot verified",
        )

    _ = verify_snapshot_command


def _register_publication(app: typer.Typer, service: CliApplication) -> None:
    @app.command("publish-dist")
    def publish_dist_command(
        snapshot: Annotated[Path, typer.Option("--snapshot")],
        expected_sha: Annotated[str, typer.Option("--expected-sha")],
        remote: Annotated[str, typer.Option("--remote")] = "origin",
        branch: Annotated[str, typer.Option("--branch")] = DIST_BRANCH,
    ) -> None:
        if branch != DIST_BRANCH:
            _emit(
                {
                    "command": "publish-dist",
                    "error_category": "publication",
                    "exit_code": 6,
                },
                "Publication rejected",
            )
            raise typer.Exit(6)
        try:
            result = service.publish(
                PublicationCommand(snapshot, remote, branch, expected_sha, Path.cwd())
            )
        except (
            GitCommandError,
            InvalidPublicationError,
            SnapshotIntegrityError,
            StalePublicationError,
        ) as error:
            log_exception(error)
            _emit(
                {
                    "command": "publish-dist",
                    "error_category": "publication",
                    "exit_code": 6,
                },
                "Publication failed",
            )
            raise typer.Exit(6) from None
        except Exception as error:  # noqa: BLE001, BROAD_EXCEPT_OK
            log_exception(error)
            raise typer.Exit(6) from None
        match result:
            case Published(sha=sha):
                status = "published"
            case Unchanged(sha=sha):
                status = "unchanged"
        _emit(
            {
                "command": "publish-dist",
                "exit_code": 0,
                "result": status,
                "sha": sha,
            },
            f"Publication complete: {status}",
        )

    _ = publish_dist_command


app = create_app()
