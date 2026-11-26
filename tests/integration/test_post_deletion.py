"""Deleting posts from a dist candidate and from a live local /data directory."""

from __future__ import annotations

import fcntl
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from social_media_subscriber.application.post_deletion import (
    PostDeletionInputError,
    delete_posts_to_output,
)
from social_media_subscriber.application.results import (
    CollectionExitCode,
    aborted_result,
)
from social_media_subscriber.domain.ids import PostId, record_filename
from social_media_subscriber.publishing import local as local_publisher
from social_media_subscriber.service import local
from social_media_subscriber.storage.repository import SnapshotRepository
from tests.integration._collection_application_support import settings
from tests.post_deletion_fixtures import LINKEDIN_URL, seed_snapshot

if TYPE_CHECKING:
    from social_media_subscriber.application.collect import CollectionRequest
    from social_media_subscriber.application.results import CollectionResult
    from social_media_subscriber.storage.binary import FilePayload


def _post_ids(root: Path) -> list[str]:
    validated = SnapshotRepository(root).read_optional()
    assert validated is not None
    return [str(post.id) for post in validated.state.posts]


def _record(root: Path, platform: str, post_id: str) -> Path:
    return root / "posts" / platform / record_filename(PostId(post_id))


def test_output_mode_writes_a_verified_candidate_and_keeps_the_source(
    tmp_path: Path,
) -> None:
    source = tmp_path / "previous"
    _ = seed_snapshot(source)
    before = SnapshotRepository(source).read_optional()
    assert before is not None
    output = tmp_path / "candidate"

    result = delete_posts_to_output(source, output, ("linkedin:post:1",))

    assert result.post_ids == ("linkedin:post:1",)
    assert result.media_files == 1
    assert result.media_entries == 2
    verified = SnapshotRepository(output).read_optional()
    assert verified is not None
    assert result.summary == verified.summary
    assert verified.summary.post_count == 2
    assert not (output / "media/linkedin/1").exists()
    assert not _record(output, "linkedin", "linkedin:post:1").exists()
    after = SnapshotRepository(source).read_optional()
    assert after is not None
    assert after.summary == before.summary


def test_output_mode_rejects_writing_over_its_source(tmp_path: Path) -> None:
    source = tmp_path / "previous"
    _ = seed_snapshot(source)

    with pytest.raises(PostDeletionInputError):
        _ = delete_posts_to_output(source, source, ("linkedin:post:1",))


def test_local_mode_removes_record_media_and_queue_entries_in_place(
    tmp_path: Path,
) -> None:
    public = tmp_path / "public"
    _ = seed_snapshot(public)
    private = tmp_path / "private"

    result = local.delete_posts_local(public, private, ("linkedin:post:1",))

    assert result is not None
    assert result.post_ids == ("linkedin:post:1",)
    assert result.summary.post_count == 2
    assert not _record(public, "linkedin", "linkedin:post:1").exists()
    assert not (public / "media/linkedin/1").exists()
    assert (public / "media/linkedin/2/main-images/0.webp").is_file()
    assert "linkedin:post:1" not in (public / "state.json").read_text()
    assert _post_ids(public) == ["linkedin:post:2", "x:post:7"]
    assert not (private / "candidate").exists()


def test_local_mode_removes_directories_left_empty_by_the_last_platform_post(
    tmp_path: Path,
) -> None:
    public = tmp_path / "public"
    _ = seed_snapshot(public)

    result = local.delete_posts_local(public, tmp_path / "private", ("x:post:7",))

    assert result is not None
    assert not (public / "posts/x").exists()
    assert not (public / "media/x").exists()
    assert _post_ids(public) == ["linkedin:post:1", "linkedin:post:2"]


def test_local_mode_skips_while_another_worker_holds_the_lock(tmp_path: Path) -> None:
    public = tmp_path / "public"
    _ = seed_snapshot(public)
    private = tmp_path / "private"
    private.mkdir()

    with (private / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = local.delete_posts_local(public, private, ("linkedin:post:1",))

    assert result is None
    assert "linkedin:post:1" in _post_ids(public)


def test_local_mode_refuses_while_a_refresh_has_unfinished_media_work(
    tmp_path: Path,
) -> None:
    public = tmp_path / "public"
    _ = seed_snapshot(public)
    private = tmp_path / "private"
    (private / "work").mkdir(parents=True)

    with pytest.raises(local.UnfinishedRefreshError):
        _ = local.delete_posts_local(public, private, ("linkedin:post:1",))

    assert "linkedin:post:1" in _post_ids(public)


def test_local_mode_unmatched_selector_changes_nothing(tmp_path: Path) -> None:
    public = tmp_path / "public"
    _ = seed_snapshot(public)
    private = tmp_path / "private"

    with pytest.raises(PostDeletionInputError):
        _ = local.delete_posts_local(
            public, private, ("linkedin:post:1", "linkedin:post:404")
        )

    assert _post_ids(public) == ["linkedin:post:1", "linkedin:post:2", "x:post:7"]
    assert not (private / "candidate").exists()


def test_interrupted_local_deletion_is_finished_by_the_next_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    public = tmp_path / "public"
    _ = seed_snapshot(public)
    private = tmp_path / "private"
    atomic_file = local_publisher.atomic_file

    def interrupted(
        root: Path, relative: Path, payload: FilePayload, *, immutable: bool = False
    ) -> None:
        atomic_file(root, relative, payload, immutable=immutable)
        if relative == Path("posts.json"):
            message = "synthetic publication interruption"
            raise OSError(message)

    with monkeypatch.context() as crash:
        crash.setattr(local_publisher, "atomic_file", interrupted)
        with pytest.raises(OSError, match="synthetic publication interruption"):
            _ = local.delete_posts_local(public, private, ("linkedin:post:1",))
    assert (private / "candidate").exists()
    assert _record(public, "linkedin", "linkedin:post:1").exists()

    async def collect(request: CollectionRequest) -> CollectionResult:
        # Candidate replay must finish the deletion before any provider call.
        assert not request.candidate_snapshot_dir.exists()
        return aborted_result(CollectionExitCode.PROVIDER)

    monkeypatch.setattr(local, "collect_snapshot", collect)
    _ = local.refresh_local(public, private, settings(LINKEDIN_URL))

    assert not _record(public, "linkedin", "linkedin:post:1").exists()
    assert not (public / "media/linkedin/1").exists()
    assert _post_ids(public) == ["linkedin:post:2", "x:post:7"]


def test_interrupted_local_deletion_is_finished_by_the_next_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    public = tmp_path / "public"
    _ = seed_snapshot(public)
    private = tmp_path / "private"
    atomic_file = local_publisher.atomic_file

    def interrupted(
        root: Path, relative: Path, payload: FilePayload, *, immutable: bool = False
    ) -> None:
        atomic_file(root, relative, payload, immutable=immutable)
        if relative == Path("posts.json"):
            message = "synthetic publication interruption"
            raise OSError(message)

    with monkeypatch.context() as crash:
        crash.setattr(local_publisher, "atomic_file", interrupted)
        with pytest.raises(OSError, match="synthetic publication interruption"):
            _ = local.delete_posts_local(public, private, ("linkedin:post:1",))

    result = local.delete_posts_local(public, private, ("x:post:7",))

    assert result is not None
    assert not _record(public, "linkedin", "linkedin:post:1").exists()
    assert not (public / "media/linkedin/1").exists()
    assert _post_ids(public) == ["linkedin:post:2"]
