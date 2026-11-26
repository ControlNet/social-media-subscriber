"""The delete-post command's modes, exit codes, and machine reports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest
from pydantic import TypeAdapter
from typer.testing import CliRunner

from social_media_subscriber.application.post_deletion import (
    PostDeletionInputCategory,
    PostDeletionInputError,
    PostDeletionResult,
)
from social_media_subscriber.cli import create_app
from social_media_subscriber.service.local import UnfinishedRefreshError
from social_media_subscriber.storage.repository import SnapshotIntegrityError
from social_media_subscriber.storage.snapshot import SnapshotSummary
from tests.post_deletion_fixtures import seed_snapshot
from tests.unit.test_cli import FakeApplication

if TYPE_CHECKING:
    from pathlib import Path

    from social_media_subscriber.cli_application import PostDeletionCommand


_REPORT = TypeAdapter(dict[str, object])


@dataclass(slots=True)
class DeletingApplication(FakeApplication):
    delete_calls: list[PostDeletionCommand] = field(default_factory=list)
    delete_outcome: PostDeletionResult | Exception | None = field(
        default_factory=lambda: PostDeletionResult(
            ("x:post:7",), 1, 0, SnapshotSummary(2, 3, None)
        )
    )

    def delete_posts(self, command: PostDeletionCommand) -> PostDeletionResult | None:
        self.delete_calls.append(command)
        if isinstance(self.delete_outcome, Exception):
            raise self.delete_outcome
        return self.delete_outcome


def _report(output: str) -> dict[str, object]:
    lines = [line for line in output.splitlines() if line.startswith("{")]
    assert len(lines) == 1
    return _REPORT.validate_json(lines[0])


def test_state_dir_mode_reports_removed_posts() -> None:
    application = DeletingApplication()

    result = CliRunner().invoke(
        create_app(application),
        [
            "delete-post",
            "--state-dir",
            "/state",
            "x:post:7",
            "https://x.com/a/status/7",
        ],
    )

    assert result.exit_code == 0
    assert _report(result.output) == {
        "account_count": 2,
        "command": "delete-post",
        "digest": None,
        "exit_code": 0,
        "post_count": 3,
        "removed_media_entries": 0,
        "removed_media_files": 1,
        "removed_post_ids": ["x:post:7"],
    }
    (command,) = application.delete_calls
    assert command.selectors == ("x:post:7", "https://x.com/a/status/7")
    assert str(command.snapshot) == "/data"
    assert command.output is None


@pytest.mark.parametrize(
    "mode", [[], ["--output", "candidate", "--state-dir", "/state"]]
)
def test_exactly_one_mode_is_required(mode: list[str]) -> None:
    application = DeletingApplication()

    result = CliRunner().invoke(
        create_app(application), ["delete-post", *mode, "x:post:7"]
    )

    assert result.exit_code == 2
    assert _report(result.output)["error_category"] == "input"
    assert application.delete_calls == []


@pytest.mark.parametrize(
    ("outcome", "exit_code", "category"),
    [
        (
            PostDeletionInputError(PostDeletionInputCategory.UNMATCHED, (2,)),
            2,
            "input",
        ),
        (SnapshotIntegrityError("synthetic"), 5, "integrity"),
        (UnfinishedRefreshError(), 75, "busy"),
        (None, 75, "busy"),
    ],
)
def test_failures_map_to_stable_exit_codes(
    outcome: Exception | None, exit_code: int, category: str
) -> None:
    application = DeletingApplication(delete_outcome=outcome)

    result = CliRunner().invoke(
        create_app(application),
        ["delete-post", "--state-dir", "/state", "x:post:7"],
    )

    assert result.exit_code == exit_code
    assert _report(result.output) == {
        "command": "delete-post",
        "error_category": category,
        "exit_code": exit_code,
    }


def test_output_candidate_passes_verify_snapshot(tmp_path: Path) -> None:
    source = tmp_path / "previous"
    _ = seed_snapshot(source)
    candidate = tmp_path / "candidate"
    runner = CliRunner()

    deleted = runner.invoke(
        create_app(),
        [
            "delete-post",
            "--snapshot",
            str(source),
            "--output",
            str(candidate),
            "https://x.com/synthetic/status/7",
        ],
    )
    verified = runner.invoke(create_app(), ["verify-snapshot", str(candidate)])

    assert deleted.exit_code == 0
    assert verified.exit_code == 0
    report = _report(deleted.output)
    assert report["removed_post_ids"] == ["x:post:7"]
    assert report["digest"] == _report(verified.output)["digest"]
    assert _report(verified.output)["post_count"] == 2
