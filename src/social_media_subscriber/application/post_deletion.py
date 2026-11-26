"""Remove posts that were deleted upstream from one complete snapshot."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Final

from social_media_subscriber.platforms.linkedin import (
    LinkedInPostUrlError,
)
from social_media_subscriber.platforms.linkedin import (
    canonical_post_url as canonical_linkedin_post_url,
)
from social_media_subscriber.platforms.x import XPostUrlError
from social_media_subscriber.platforms.x import (
    canonical_post_url as canonical_x_post_url,
)
from social_media_subscriber.storage.repository import (
    SnapshotIntegrityCategory,
    SnapshotIntegrityError,
    SnapshotRepository,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from social_media_subscriber.domain.post import Post
    from social_media_subscriber.storage.run_state import MediaFailure
    from social_media_subscriber.storage.snapshot import SnapshotState, SnapshotSummary

_POST_ID: Final = re.compile(r"(?:linkedin|x):post:\S+\Z")
_LINKEDIN_ACTIVITY_URL: Final = re.compile(
    r"https://www\.linkedin\.com/feed/update/urn:li:activity:([0-9]+)/?\Z"
)


class PostDeletionInputCategory(StrEnum):
    """Closed categories for rejected deletion requests."""

    EMPTY = "empty"
    SAME_PATH = "same_path"
    UNMATCHED = "unmatched"


@dataclass(frozen=True, slots=True)
class PostDeletionInputError(Exception):
    """Reject a request without changing any snapshot."""

    category: PostDeletionInputCategory
    unmatched_positions: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class PostRemoval:
    """A snapshot state without the selected posts and what was dropped."""

    state: SnapshotState
    post_ids: tuple[str, ...]
    media_files: int
    media_entries: int


@dataclass(frozen=True, slots=True)
class PostDeletionResult:
    """Machine report for a written snapshot without the selected posts."""

    post_ids: tuple[str, ...]
    media_files: int
    media_entries: int
    summary: SnapshotSummary


def _selector_key(selector: str) -> str | None:
    """Return the Post ID or canonical URL a selector names, if any."""
    value = selector.strip()
    if _POST_ID.fullmatch(value):
        return value
    try:
        # X status IDs are global, so a renamed handle still names the same post.
        return f"x:post:{canonical_x_post_url(value).rsplit('/', 1)[1]}"
    except XPostUrlError:
        pass
    try:
        url = canonical_linkedin_post_url(value)
    except LinkedInPostUrlError:
        return None
    activity = _LINKEDIN_ACTIVITY_URL.fullmatch(url)
    return f"linkedin:post:{activity.group(1)}" if activity else url


def _select(posts: Sequence[Post], selectors: Sequence[str]) -> tuple[Post, ...]:
    if not selectors:
        raise PostDeletionInputError(PostDeletionInputCategory.EMPTY)
    by_key = {str(post.id): post for post in posts} | {
        post.canonical_url: post for post in posts
    }
    selected: dict[str, Post] = {}
    unmatched: list[int] = []
    for position, selector in enumerate(selectors, start=1):
        key = _selector_key(selector)
        post = None if key is None else by_key.get(key)
        if post is None:
            unmatched.append(position)
        else:
            selected[str(post.id)] = post
    if unmatched:
        raise PostDeletionInputError(
            PostDeletionInputCategory.UNMATCHED, tuple(unmatched)
        )
    return tuple(selected.values())


def remove_posts(state: SnapshotState, selectors: Sequence[str]) -> PostRemoval:
    """Drop selected posts, their owned media, and their media retry entries."""
    selected = _select(state.posts, selectors)
    post_ids = {str(post.id) for post in selected}
    # Media paths are media/{platform}/{platform_post_id}/..., owned by one post.
    owners = {
        Path("media", post.platform.value, post.platform_post_id) for post in selected
    }
    media = {
        path: payload
        for path, payload in state.media.items()
        if Path(*path.parts[:3]) not in owners
    }
    run_state = state.run_state
    media_entries = 0
    if run_state is not None:

        def keep(entries: tuple[MediaFailure, ...]) -> tuple[MediaFailure, ...]:
            return tuple(entry for entry in entries if entry.post_id not in post_ids)

        pending = keep(run_state.pending_media)
        failed = keep(run_state.failed_media)
        media_entries = (
            len(run_state.pending_media)
            + len(run_state.failed_media)
            - len(pending)
            - len(failed)
        )
        run_state = run_state.model_copy(
            update={"pending_media": pending, "failed_media": failed}
        )
    return PostRemoval(
        replace(
            state,
            posts=tuple(post for post in state.posts if str(post.id) not in post_ids),
            run_state=run_state,
            media=media,
        ),
        tuple(sorted(post_ids)),
        len(state.media) - len(media),
        media_entries,
    )


def delete_posts_to_output(
    snapshot: Path, output: Path, selectors: Sequence[str]
) -> PostDeletionResult:
    """Write a complete candidate without the selected posts for publish-dist."""
    if snapshot.resolve() == output.resolve():
        raise PostDeletionInputError(PostDeletionInputCategory.SAME_PATH)
    validated = SnapshotRepository(snapshot).read_optional()
    if validated is None:
        raise SnapshotIntegrityError(SnapshotIntegrityCategory.INVENTORY)
    removal = remove_posts(validated.state, selectors)
    summary = SnapshotRepository(output).write(removal.state)
    return PostDeletionResult(
        removal.post_ids, removal.media_files, removal.media_entries, summary
    )
