"""Synthetic snapshots for post deletion tests; every value is test-only."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from social_media_subscriber.domain.account import Account
from social_media_subscriber.domain.ids import AccountId, PlatformPostId
from social_media_subscriber.domain.platform import AccountKind, Platform
from social_media_subscriber.domain.post import Post
from social_media_subscriber.storage.binary import BinaryFile
from social_media_subscriber.storage.repository import SnapshotRepository
from social_media_subscriber.storage.run_state import MediaFailure, RunState
from social_media_subscriber.storage.snapshot import SnapshotState

LINKEDIN_URL = "https://www.linkedin.com/in/synthetic/"
X_URL = "https://x.com/synthetic/"
_SEEN = datetime(2026, 8, 1, tzinfo=UTC)


def linkedin_post(number: int) -> Post:
    """Return a LinkedIn post whose first image is archived locally."""
    return Post(
        platform_post_id=PlatformPostId(str(number)),
        account_profile_url=AccountId(LINKEDIN_URL),
        canonical_url=f"https://www.linkedin.com/feed/update/urn:li:activity:{number}/",
        published_at=datetime(2026, 8, number, tzinfo=UTC),
        first_seen_at=_SEEN,
        type="post",
        content={
            "images": [
                {"url": f"/social-media/media/linkedin/{number}/main-images/0.webp"},
                {"url": f"https://media.licdn.com/synthetic-{number}.jpg"},
            ]
        },
    )


def x_post(number: int) -> Post:
    """Return an X post whose photo is archived locally."""
    return Post(
        platform_post_id=PlatformPostId(str(number)),
        account_profile_url=AccountId(X_URL),
        canonical_url=f"https://x.com/synthetic/status/{number}",
        published_at=datetime(2026, 8, 9, tzinfo=UTC),
        first_seen_at=_SEEN,
        type="tweet",
        content={
            "media": [
                {
                    "type": "photo",
                    "mediaUrl": f"/social-media/media/x/{number}/main-images/0.webp",
                }
            ]
        },
    )


def _failure(post: Post, index: int) -> MediaFailure:
    return MediaFailure(
        post_id=str(post.id),
        scope="main-images",
        index=index,
        source_url=f"https://media.example.test/{post.platform_post_id}-{index}.jpg",
        failed_runs=1,
        error="download",
    )


def seed_snapshot(root: Path, *, include_x: bool = True) -> SnapshotState:
    """Write a valid snapshot with two LinkedIn posts and optionally one X post."""
    posts = [linkedin_post(1), linkedin_post(2)]
    accounts = [
        Account(
            platform=Platform.LINKEDIN,
            kind=AccountKind.PERSON,
            profile_url=LINKEDIN_URL,
            first_seen_at=_SEEN,
        )
    ]
    if include_x:
        posts.append(x_post(7))
        accounts.append(
            Account(
                platform=Platform.X,
                kind=AccountKind.PROFILE,
                profile_url=X_URL,
                first_seen_at=_SEEN,
            )
        )
    sources = root.parent / f"{root.name}-media-sources"
    sources.mkdir(parents=True)
    media: dict[Path, BinaryFile] = {}
    for post in posts:
        relative = Path(f"media/{post.platform.value}/{post.platform_post_id}")
        relative /= "main-images/0.webp"
        source = sources / f"{post.platform.value}-{post.platform_post_id}.webp"
        _ = source.write_bytes(f"synthetic media {post.id}".encode())
        media[relative] = BinaryFile.inspect(source)
    state = SnapshotState(
        tuple(accounts),
        tuple(posts),
        RunState(
            accounts={LINKEDIN_URL: _SEEN},
            pending_media=(_failure(posts[0], 1), _failure(posts[1], 1)),
            failed_media=(_failure(posts[0], 2),),
        ),
        media,
    )
    _ = SnapshotRepository(root).write(state)
    return state
