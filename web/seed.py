"""Seed sample activity data into the per-platform SQLite databases.

This is meant for first-run / demo usage so the dashboard at
http://localhost:7171 has something to show. Re-running this script is
a no-op for items already inserted because the core `Database` uses
deterministic SHA-256 activity IDs and `INSERT OR IGNORE`.

Every record goes through `profile_activity_core.validation`, so any
seed data that doesn't match the schema will be rejected loudly
instead of being silently written.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from profile_activity_core.database import Database
from profile_activity_core.models import Activity


REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "data"

PLATFORM_DBS: dict[str, Path] = {
    "facebook": DATA_DIR / "facebook" / "activity.db",
    "x": DATA_DIR / "x" / "activity.db",
    "linkedin": DATA_DIR / "linkedin" / "activity.db",
}


def _activity(
    source: str,
    activity_type: str,
    title: str,
    body: str,
    url: str,
    created_at: datetime,
    *,
    actor: str = "",
    target: str = "",
    metadata: dict | None = None,
) -> Activity:
    iso = created_at.replace(microsecond=0).isoformat()
    return Activity(
        id=Activity.build_id(
            source=source,
            activity_type=activity_type,
            created_at=iso,
            title=title,
            body=body,
            source_file="seed.py",
        ),
        source=source,
        activity_type=activity_type,
        title=title,
        body=body,
        url=url,
        created_at=iso,
        updated_at=iso,
        actor=actor,
        target=target,
        metadata=metadata or {},
    )


def facebook_sample() -> list[Activity]:
    base = datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc)
    return [
        _activity(
            "facebook",
            "posts",
            "Family hike at Clingmans Dome",
            "Photos from this morning. Trail was muddy but the view made up for it.",
            "https://facebook.com/example/posts/1",
            base,
            actor="me",
        ),
        _activity(
            "facebook",
            "comments",
            "Re: Family hike at Clingmans Dome",
            "Beautiful! Which trailhead did you start from?",
            "https://facebook.com/example/posts/1#c1",
            base + timedelta(minutes=12),
            actor="friend-a",
            target="me",
        ),
        _activity(
            "facebook",
            "reactions",
            "Liked: Family hike at Clingmans Dome",
            "",
            "https://facebook.com/example/posts/1#r1",
            base + timedelta(minutes=14),
            actor="friend-b",
            target="me",
            metadata={"reaction_type": "love"},
        ),
        _activity(
            "facebook",
            "shares",
            "Shared: New Tennessee valley map",
            "Useful resource for planning weekend trips.",
            "https://facebook.com/example/posts/2",
            base + timedelta(hours=2),
            actor="me",
        ),
        _activity(
            "facebook",
            "groups_activity",
            "Posted in Smoky Mountains Hikers",
            "Planning a sunrise run up Alum Cave on Saturday. Anyone want to join?",
            "https://facebook.com/groups/smh/posts/77",
            base + timedelta(hours=4),
            actor="me",
            target="Smoky Mountains Hikers",
        ),
        _activity(
            "facebook",
            "pages_activity",
            "Visited page: Great Smoky Mountains NPS",
            "",
            "https://facebook.com/pages/great-smoky-mountains-nps",
            base + timedelta(hours=6),
            actor="me",
            target="Great Smoky Mountains NPS",
        ),
        _activity(
            "facebook",
            "profile_changes",
            "Updated intro",
            "Added 'photographer' to bio.",
            "",
            base + timedelta(days=1),
            actor="me",
        ),
        _activity(
            "facebook",
            "login_security_events",
            "New login from Knoxville, TN",
            "Reviewed and approved.",
            "",
            base + timedelta(days=2),
            actor="me",
            metadata={"ip": "redacted", "device": "iPhone"},
        ),
    ]


def x_sample() -> list[Activity]:
    base = datetime(2026, 6, 3, 12, 0, tzinfo=timezone.utc)
    return [
        _activity(
            "x",
            "tweets",
            "Shipping our read-only dashboard for Audify.",
            "Light FastAPI layer on top of the existing Database class. Port 7171.",
            "https://x.com/example/status/1001",
            base,
            actor="me",
        ),
        _activity(
            "x",
            "replies",
            "Re: Shipping our read-only dashboard",
            "Curious how you handle schema migrations across platforms.",
            "https://x.com/example/status/1001#r1",
            base + timedelta(minutes=8),
            actor="follower-a",
            target="me",
        ),
        _activity(
            "x",
            "likes",
            "Liked: SQLite on its 25th birthday",
            "",
            "https://x.com/datalayer/status/9999",
            base + timedelta(hours=1),
            actor="me",
            target="@datalayer",
            metadata={"reaction_type": "like"},
        ),
        _activity(
            "x",
            "reposts",
            "Reposted: Software engineering radio",
            "",
            "https://x.com/se_radio/status/4242",
            base + timedelta(hours=3),
            actor="me",
            target="@se_radio",
        ),
        _activity(
            "x",
            "bookmarks",
            "Bookmarked: Quiet quitting is just doing your job.",
            "",
            "https://x.com/calebb/status/7777",
            base + timedelta(hours=5),
            actor="me",
            target="@calebb",
        ),
        _activity(
            "x",
            "follows",
            "Followed @mickpletcher",
            "",
            "https://x.com/mickpletcher",
            base + timedelta(days=1),
            actor="me",
            target="@mickpletcher",
        ),
        _activity(
            "x",
            "lists",
            "Added @verge to list 'Tech news'",
            "",
            "https://x.com/i/lists/1234",
            base + timedelta(days=2),
            actor="me",
        ),
        _activity(
            "x",
            "dm_metadata",
            "DM metadata only: 42 unread threads",
            "Body content not included. Counts and participants only.",
            "",
            base + timedelta(days=3),
            actor="me",
            metadata={"participant_count": 42, "contains_personal": False},
        ),
    ]


def linkedin_sample() -> list[Activity]:
    base = datetime(2026, 6, 5, 8, 30, tzinfo=timezone.utc)
    return [
        _activity(
            "linkedin",
            "posts",
            "Hired our second backend engineer",
            "Excited to grow the team and ship more reliable APIs.",
            "https://linkedin.com/feed/update/urn:li:share:7001",
            base,
            actor="me",
        ),
        _activity(
            "linkedin",
            "comments",
            "Re: Hired our second backend engineer",
            "Congrats! How big is the eng org now?",
            "https://linkedin.com/feed/update/urn:li:share:7001#c1",
            base + timedelta(minutes=20),
            actor="connection-a",
            target="me",
        ),
        _activity(
            "linkedin",
            "reactions",
            "Liked: Hired our second backend engineer",
            "",
            "https://linkedin.com/feed/update/urn:li:share:7001#r1",
            base + timedelta(minutes=22),
            actor="connection-b",
            target="me",
            metadata={"reaction_type": "celebrate"},
        ),
        _activity(
            "linkedin",
            "shares",
            "Shared: The rise of small local-first SaaS",
            "Great post on tools that respect user data sovereignty.",
            "https://linkedin.com/feed/update/urn:li:share:7002",
            base + timedelta(hours=2),
            actor="me",
        ),
        _activity(
            "linkedin",
            "connections",
            "Connected with Ada",
            "Met at the local-first meetup.",
            "https://linkedin.com/in/ada-lovelace",
            base + timedelta(days=1),
            actor="me",
            target="Ada",
        ),
        _activity(
            "linkedin",
            "search_history",
            "Searched: 'fastapi sqlite dashboard'",
            "Search runs only; no private results captured.",
            "",
            base + timedelta(days=2),
            actor="me",
            metadata={"query": "fastapi sqlite dashboard", "result_count": 12},
        ),
        _activity(
            "linkedin",
            "companies_followed",
            "Followed: Local-First Conf",
            "",
            "https://linkedin.com/company/local-first-conf",
            base + timedelta(days=3),
            actor="me",
            target="Local-First Conf",
        ),
        _activity(
            "linkedin",
            "profile_changes",
            "Updated headline",
            "New headline: 'Engineer building local-first dashboards.'",
            "",
            base + timedelta(days=4),
            actor="me",
        ),
    ]


SAMPLES: dict[str, list[Activity]] = {
    "facebook": facebook_sample(),
    "x": x_sample(),
    "linkedin": linkedin_sample(),
}


def seed_platform(name: str) -> dict[str, int]:
    db_path = PLATFORM_DBS[name]
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # strict_validation=True so bad seed data fails loudly instead of
    # silently writing junk into the SQLite db.
    database = Database(db_path, strict_validation=True)
    database.init_db()
    inserted = 0
    skipped = 0
    for activity in SAMPLES[name]:
        if database.insert_activity(activity):
            database.insert_raw_item(
                source=activity.source,
                source_file="seed.py",
                activity_id=activity.id,
                raw_item={
                    "seeded": True,
                    "title": activity.title,
                    "body": activity.body,
                },
            )
            inserted += 1
        else:
            skipped += 1
    return {"inserted": inserted, "skipped": skipped, "total": inserted + skipped}


def seed_all() -> dict[str, dict[str, int]]:
    return {name: seed_platform(name) for name in PLATFORM_DBS}


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed sample activity data")
    parser.add_argument(
        "--platform",
        choices=list(PLATFORM_DBS.keys()),
        help="Seed only one platform instead of all three.",
    )
    args = parser.parse_args()

    if args.platform:
        result = {args.platform: seed_platform(args.platform)}
    else:
        result = seed_all()

    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
