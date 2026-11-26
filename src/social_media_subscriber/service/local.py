"""One-shot local refresh with a persistent lock and publication recovery."""

from __future__ import annotations

import fcntl
import shutil
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, TextIO

import anyio
import structlog

from social_media_subscriber.application.collect import (
    CollectionRequest,
    collect_snapshot,
)
from social_media_subscriber.application.post_deletion import (
    PostDeletionResult,
    remove_posts,
)
from social_media_subscriber.application.results import (
    CollectionExitCode,
    CollectionResult,
)
from social_media_subscriber.publishing.local import publish_local
from social_media_subscriber.storage.repository import (
    SnapshotIntegrityCategory,
    SnapshotIntegrityError,
    SnapshotRepository,
)
from social_media_subscriber.storage.safe_directory import UnsafePathError

_LOGGER = structlog.stdlib.get_logger()

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from social_media_subscriber.settings import Settings


class UnfinishedRefreshError(Exception):
    """A saved refresh would restore deleted posts if it resumed later."""


def _checked_roots(snapshot: Path, state_dir: Path) -> tuple[Path, Path]:
    snapshot = snapshot.absolute()
    state_dir = state_dir.absolute()
    if (
        snapshot == state_dir
        or snapshot in state_dir.parents
        or state_dir in snapshot.parents
    ):
        raise UnsafePathError
    if snapshot.is_symlink() or state_dir.is_symlink():
        raise UnsafePathError
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return snapshot, state_dir


class _RunLock:
    """Hold the worker lock shared by scheduled and manual commands."""

    def __init__(self, state_dir: Path) -> None:
        self._path: Path = state_dir / "run.lock"
        self._file: TextIO | None = None

    def __enter__(self) -> bool:
        if self._path.is_symlink():
            raise UnsafePathError
        self._file = self._path.open("a")
        try:
            fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def __exit__(self, *_: object) -> None:
        if self._file is not None:
            self._file.close()


def refresh_local(
    snapshot: Path, state_dir: Path, settings: Settings
) -> CollectionResult | None:
    """Resume a complete interrupted publication before collecting again."""
    snapshot, state_dir = _checked_roots(snapshot, state_dir)
    with _RunLock(state_dir) as locked:
        if not locked:
            _LOGGER.info("service.refresh.skipped", reason="lock_held")
            return None
        started = time.monotonic()
        _LOGGER.info("service.refresh.started")
        result = _refresh_locked(snapshot, state_dir, settings)
        _LOGGER.info(
            "service.refresh.completed",
            exit_code=int(result.exit_code),
            elapsed_seconds=round(time.monotonic() - started, 1),
        )
        return result


def _publish_candidate(snapshot: Path, state_dir: Path, *, recovery: bool) -> None:
    candidate = state_dir / "candidate"
    work = state_dir / "work"
    _LOGGER.info("snapshot.publish.started", recovery=recovery)
    # Promoted candidates contain complete JSON and any newly archived media.
    publish_local(candidate, snapshot)
    if work.exists():
        shutil.rmtree(work)
    shutil.rmtree(candidate)
    _LOGGER.info("snapshot.publish.completed", recovery=recovery)


def _refresh_locked(
    snapshot: Path, state_dir: Path, settings: Settings
) -> CollectionResult:
    candidate = state_dir / "candidate"
    work = state_dir / "work"
    if work.is_symlink():
        raise UnsafePathError
    if candidate.exists():
        _publish_candidate(snapshot, state_dir, recovery=True)
    previous = snapshot
    if not snapshot.exists() or not any(snapshot.iterdir()):
        previous = state_dir / "absent-baseline"
        if previous.exists():
            raise UnsafePathError
    result = anyio.run(
        collect_snapshot,
        CollectionRequest(
            settings,
            previous,
            candidate,
            datetime.now(UTC),
            local_media_root=snapshot,
            work_dir=work,
        ),
    )
    if result.exit_code in (CollectionExitCode.SUCCESS, CollectionExitCode.PARTIAL):
        _publish_candidate(snapshot, state_dir, recovery=False)
    return result


def delete_posts_local(
    snapshot: Path, state_dir: Path, selectors: Sequence[str]
) -> PostDeletionResult | None:
    """Remove posts from the public directory under the refresh lock."""
    snapshot, state_dir = _checked_roots(snapshot, state_dir)
    with _RunLock(state_dir) as locked:
        if not locked:
            _LOGGER.info("service.delete.skipped", reason="lock_held")
            return None
        candidate = state_dir / "candidate"
        work = state_dir / "work"
        if work.is_symlink() or candidate.is_symlink():
            raise UnsafePathError
        if candidate.exists():
            _publish_candidate(snapshot, state_dir, recovery=True)
        if work.exists():
            raise UnfinishedRefreshError
        repository = SnapshotRepository(snapshot, local_media_root=snapshot)
        validated = repository.read_optional()
        if validated is None:
            raise SnapshotIntegrityError(SnapshotIntegrityCategory.INVENTORY)
        removal = remove_posts(validated.state, selectors)
        # The candidate holds JSON only; publication then prunes the removed
        # record and media files. A crash leaves the candidate for replay.
        _ = SnapshotRepository(candidate, local_media_root=snapshot).write(
            removal.state
        )
        _publish_candidate(snapshot, state_dir, recovery=False)
        published = repository.read_optional()
        if published is None:
            raise SnapshotIntegrityError(SnapshotIntegrityCategory.INVENTORY)
        _LOGGER.info(
            "service.delete.completed",
            posts=len(removal.post_ids),
            media_files=removal.media_files,
        )
        return PostDeletionResult(
            removal.post_ids,
            removal.media_files,
            removal.media_entries,
            published.summary,
        )
