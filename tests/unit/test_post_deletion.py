"""Selecting and removing upstream-deleted posts from one snapshot state."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from social_media_subscriber.application.post_deletion import (
    PostDeletionInputError,
    remove_posts,
)
from tests.post_deletion_fixtures import seed_snapshot

if TYPE_CHECKING:
    from social_media_subscriber.storage.snapshot import SnapshotState


@pytest.fixture
def state(tmp_path: Path) -> SnapshotState:
    return seed_snapshot(tmp_path / "snapshot")


@pytest.mark.parametrize(
    "selector",
    [
        "linkedin:post:1",
        "https://www.linkedin.com/feed/update/urn:li:activity:1/",
        "https://linkedin.com/feed/update/urn:li:activity:1",
        "https://www.linkedin.com/feed/update/urn:li:activity:1/?utm_source=share",
    ],
)
def test_linkedin_post_is_selected_by_id_or_url(
    state: SnapshotState, selector: str
) -> None:
    removal = remove_posts(state, (selector,))

    assert removal.post_ids == ("linkedin:post:1",)


@pytest.mark.parametrize(
    "selector",
    [
        "x:post:7",
        "https://x.com/synthetic/status/7",
        "https://twitter.com/Synthetic/status/7/",
        "https://x.com/renamed_handle/status/7",
    ],
)
def test_x_post_is_selected_by_id_or_status_url(
    state: SnapshotState, selector: str
) -> None:
    removal = remove_posts(state, (selector,))

    assert removal.post_ids == ("x:post:7",)


def test_removal_drops_only_the_selected_posts_media_and_queue_entries(
    state: SnapshotState,
) -> None:
    removal = remove_posts(state, ("linkedin:post:1", "x:post:7"))

    assert removal.post_ids == ("linkedin:post:1", "x:post:7")
    assert [str(post.id) for post in removal.state.posts] == ["linkedin:post:2"]
    assert removal.state.accounts == state.accounts
    assert set(removal.state.media) == {Path("media/linkedin/2/main-images/0.webp")}
    assert removal.media_files == 2
    run_state = removal.state.run_state
    assert run_state is not None
    assert [item.post_id for item in run_state.pending_media] == ["linkedin:post:2"]
    assert run_state.failed_media == ()
    assert state.run_state is not None
    assert run_state.accounts == state.run_state.accounts
    assert removal.media_entries == 2


def test_duplicate_selectors_remove_a_post_once(state: SnapshotState) -> None:
    removal = remove_posts(state, ("x:post:7", "https://x.com/synthetic/status/7"))

    assert removal.post_ids == ("x:post:7",)


@pytest.mark.parametrize(
    "selectors",
    [
        ("linkedin:post:1", "linkedin:post:404"),
        ("linkedin:post:1", "not a post"),
        ("linkedin:post:1", "https://example.com/status/7"),
        ("linkedin:post:1", "  "),
    ],
)
def test_any_unmatched_selector_rejects_the_whole_request(
    state: SnapshotState, selectors: tuple[str, ...]
) -> None:
    with pytest.raises(PostDeletionInputError) as raised:
        _ = remove_posts(state, selectors)

    assert raised.value.unmatched_positions == (2,)


def test_empty_request_is_rejected(state: SnapshotState) -> None:
    with pytest.raises(PostDeletionInputError):
        _ = remove_posts(state, ())
