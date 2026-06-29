"""Unit tests for ``cmd_leads_export`` in ``url_collector.py``.

Covers:
- Empty database (no leads)
- Database with only generic/authors that should be filtered out
- Real authors across multiple platforms
- Pagination (limit / offset / total / has_more)
- CSV, JSON, and Markdown output formats
- Contact extraction from body text (email, phone, Telegram, WhatsApp)
- Edge cases: zero offset, offset beyond total, limit bounding
"""

from __future__ import annotations

import csv
import json
import sys
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

import pytest

# Add repo root to path so url_collector is importable
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import url_collector  # noqa: E402


# ── Fixtures ───────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _restore_url_collector_globals():
    """Restore module globals after each test so stale state can't leak."""
    orig_data = url_collector.DATA_DIR
    orig_urls = url_collector.URLS_DB
    orig_reports = url_collector.REPORTS_DIR
    yield
    url_collector.DATA_DIR = orig_data
    url_collector.URLS_DB = orig_urls
    url_collector.REPORTS_DIR = orig_reports


def _seed_db(db_dir: Path, posts: list[dict]) -> None:
    """Create tables and populate with test data in a temp directory."""
    url_collector.DATA_DIR = db_dir
    url_collector.URLS_DB = db_dir / "urls.db"
    url_collector.REPORTS_DIR = db_dir / "reports"
    url_collector.REPORTS_DIR.mkdir(exist_ok=True)

    url_collector.init_db()
    conn = url_collector.get_db()

    now = datetime.now(timezone.utc).isoformat()

    # Insert a tracked URL (needed for the JOIN in leads-export)
    url = "https://www.linkedin.com/groups/12345/"
    conn.execute(
        """INSERT INTO tracked_urls (url, label, platform, entity_type, status, created_at)
           VALUES (?, ?, ?, ?, 'completed', ?)""",
        (url, "Test Group", "linkedin", "group", now),
    )
    url_id = conn.execute("SELECT id FROM tracked_urls WHERE url = ?", (url,)).fetchone()["id"]

    # Insert a second tracked URL for a different platform
    teams_url = "https://teams.microsoft.com/l/team/19:abc123@thread.tacv2/conversations?groupId=abc123"
    conn.execute(
        """INSERT INTO tracked_urls (url, label, platform, entity_type, status, created_at)
           VALUES (?, ?, ?, ?, 'completed', ?)""",
        (teams_url, "SMS & Voice Group", "teams", "group", now),
    )
    teams_url_id = conn.execute(
        "SELECT id FROM tracked_urls WHERE url = ?", (teams_url,)
    ).fetchone()["id"]

    for post in posts:
        pid = url_collector._post_id(
            post.get("title", ""),
            post.get("author", "unknown"),
            post.get("posted_at", now),
            post.get("platform", "linkedin"),
        )
        conn.execute(
            """INSERT OR IGNORE INTO collected_posts
                   (id, url_id, platform, entity_type, author, title, body,
                    post_url, posted_at, collected_at, metadata)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    pid,
                    post.get("url_id", url_id),
                    post.get("platform", "linkedin"),
                    post.get("entity_type", "group"),
                    post.get("author", ""),
                    post.get("title", ""),
                    post.get("body", ""),
                    post.get("post_url", ""),
                    post.get("posted_at", now),
                    now,
                    json.dumps(post.get("metadata", {})),
                ),
            )
    conn.commit()
    conn.close()


def _capture_stdout(fn, *args, **kwargs) -> str:
    """Run a function and return captured stdout."""
    buf = StringIO()
    old_stdout = sys.stdout
    sys.stdout = buf
    try:
        fn(*args, **kwargs)
    finally:
        sys.stdout = old_stdout
    return buf.getvalue()


# ── Tests ──────────────────────────────────────────────────────────────


def test_leads_export_empty_database(tmp_path: Path) -> None:
    """Empty database should report 'No leads to export'."""
    _seed_db(tmp_path, [])
    out = _capture_stdout(url_collector.cmd_leads_export, fmt="csv")
    assert "No leads to export" in out


def test_leads_export_generic_authors_only(tmp_path: Path) -> None:
    """Generic authors (Unknown, LinkedIn Member, etc.) should be filtered out."""
    now = datetime.now(timezone.utc).isoformat()
    _seed_db(
        tmp_path,
        [
            {"author": "Unknown", "title": "Post 1", "body": "Some text", "posted_at": now},
            {"author": "LinkedIn Member", "title": "Post 2", "body": "More text", "posted_at": now},
            {"author": "Pasted", "title": "Post 3", "body": "Pasted content", "posted_at": now},
        ],
    )
    out = _capture_stdout(url_collector.cmd_leads_export, fmt="csv")
    assert "No leads to export" in out


def test_leads_export_real_authors_csv(tmp_path: Path) -> None:
    """Real authors should appear in the CSV export."""
    now = datetime.now(timezone.utc).isoformat()
    _seed_db(
        tmp_path,
        [
            {
                "author": "Alice Smith",
                "title": "Post from Alice",
                "body": "Contact me at alice@example.com",
                "posted_at": now,
                "metadata": {"author_profile": "https://www.linkedin.com/in/alice/"},
            },
            {
                "author": "Alice Smith",
                "title": "Another post by Alice",
                "body": "Phone: +1234567890",
                "posted_at": now,
            },
            {
                "author": "Bob Jones",
                "title": "Bob's post",
                "body": "Visit https://bobjones.example.com",
                "posted_at": now,
                "platform": "teams",
                "url_id": 2,
                "metadata": {"author_headline": "CTO at Acme Corp"},
            },
        ],
    )
    out = _capture_stdout(url_collector.cmd_leads_export, fmt="csv")
    assert "[CSV]" in out
    assert "2 leads" in out
    assert "total: 2" in out

    # Verify CSV file content
    csv_path = tmp_path / "reports" / "leads.csv"
    assert csv_path.is_file()
    with open(csv_path) as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    # Should have 2 unique authors (Alice, Bob)
    assert len(rows) == 2

    authors = {r["author"] for r in rows}
    assert authors == {"Alice Smith", "Bob Jones"}

    # Alice should show extracted email and phone from her body texts
    alice = [r for r in rows if r["author"] == "Alice Smith"][0]
    assert alice["email"] == "alice@example.com"
    assert alice["phone"] == "+1234567890"
    assert alice["profile_url"] == "https://www.linkedin.com/in/alice/"
    assert alice["post_count"] == "2"

    # Bob should show his website and headline
    bob = [r for r in rows if r["author"] == "Bob Jones"][0]
    assert bob["website"] == "https://bobjones.example.com"
    assert bob["headline"] == "CTO at Acme Corp"
    assert bob["platform"] == "teams"
    assert bob["post_count"] == "1"


def test_leads_export_pagination_limit(tmp_path: Path) -> None:
    """Pagination should return only the requested number of leads."""
    now = datetime.now(timezone.utc).isoformat()
    authors = [
        {"author": f"User {i}", "title": f"Post {i}", "body": f"Body {i}", "posted_at": now}
        for i in range(5)
    ]

    _seed_db(tmp_path, authors)

    # Page 1: first 2 leads
    out = _capture_stdout(url_collector.cmd_leads_export, fmt="csv", limit=2, offset=0)
    assert "2 leads" in out
    assert "total: 5" in out
    csv_path = tmp_path / "reports" / "leads.csv"
    with open(csv_path) as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 2

    # Page 2: next 2 leads
    out = _capture_stdout(url_collector.cmd_leads_export, fmt="csv", limit=2, offset=2)
    assert "2 leads" in out
    assert "total: 5" in out
    with open(csv_path) as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 2

    # Page 3: last 1 lead
    out = _capture_stdout(url_collector.cmd_leads_export, fmt="csv", limit=2, offset=4)
    assert "1 leads" in out
    assert "total: 5" in out
    with open(csv_path) as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1


def test_leads_export_offset_beyond_total(tmp_path: Path) -> None:
    """Offset beyond total leads should report no leads on page."""
    now = datetime.now(timezone.utc).isoformat()
    _seed_db(
        tmp_path,
        [{"author": "Test User", "title": "Post", "body": "Body", "posted_at": now}],
    )
    out = _capture_stdout(url_collector.cmd_leads_export, fmt="csv", limit=1, offset=100)
    assert "No leads on page (offset 100)" in out
    assert "Total leads: 1" in out


def test_leads_export_json_format(tmp_path: Path) -> None:
    """JSON format should include pagination metadata (total, has_more, page)."""
    now = datetime.now(timezone.utc).isoformat()
    _seed_db(
        tmp_path,
        [
            {"author": "Test Author", "title": "Post", "body": "Hello", "posted_at": now},
        ],
    )
    out = _capture_stdout(url_collector.cmd_leads_export, fmt="json", limit=1, offset=0)
    assert "[JSON]" in out
    assert "total: 1" in out

    # Verify JSON structure
    json_path = tmp_path / "reports" / "leads.json"
    assert json_path.is_file()
    with open(json_path) as f:
        data = json.load(f)

    assert data["total"] == 1
    assert data["has_more"] is False
    assert data["page"] == {"limit": 1, "offset": 0, "count": 1}
    assert len(data["leads"]) == 1
    assert data["leads"][0]["author"] == "Test Author"


def test_leads_export_json_has_more(tmp_path: Path) -> None:
    """JSON format should report has_more=True when more pages exist."""
    now = datetime.now(timezone.utc).isoformat()
    _seed_db(
        tmp_path,
        [
            {"author": f"User {i}", "title": f"Post {i}", "body": f"Body {i}", "posted_at": now}
            for i in range(5)
        ],
    )
    _capture_stdout(url_collector.cmd_leads_export, fmt="json", limit=2, offset=0)
    json_path = tmp_path / "reports" / "leads.json"
    with open(json_path) as f:
        data = json.load(f)
    assert data["has_more"] is True
    assert data["total"] == 5
    assert data["page"]["count"] == 2


def test_leads_export_markdown_format(tmp_path: Path) -> None:
    """Markdown format should write a .md file with correct structure."""
    now = datetime.now(timezone.utc).isoformat()
    _seed_db(
        tmp_path,
        [
            {
                "author": "Alice",
                "title": "My Post",
                "body": "This is a test post with email test@test.com",
                "posted_at": now,
                "metadata": {"author_profile": "https://linkedin.com/in/alice"},
            },
        ],
    )
    out = _capture_stdout(url_collector.cmd_leads_export, fmt="md")
    assert "[MD]" in out

    md_path = tmp_path / "reports" / "leads.md"
    assert md_path.is_file()
    content = md_path.read_text()
    assert "# Leads Export" in content
    assert "Alice" in content
    assert "test@test.com" in content
    assert "https://linkedin.com/in/alice" in content
    assert "**Total leads:** 1" in content


def test_leads_export_limit_bounding(tmp_path: Path) -> None:
    """Invalid limit/offset values should be clamped to safe defaults."""
    now = datetime.now(timezone.utc).isoformat()
    _seed_db(
        tmp_path,
        [
            {"author": "User A", "title": "P1", "body": "B1", "posted_at": now},
        ],
    )
    # limit=0 should be clamped to default 100 — should still return results
    _capture_stdout(url_collector.cmd_leads_export, fmt="json", limit=0, offset=0)
    json_path = tmp_path / "reports" / "leads.json"
    with open(json_path) as f:
        data = json.load(f)
    assert data["total"] == 1
    # Verify the effective limit was clamped to 100, not 0
    assert data["page"]["limit"] == 100

    # offset=-1 should be clamped to 0
    _capture_stdout(url_collector.cmd_leads_export, fmt="json", limit=1, offset=-5)
    with open(json_path) as f:
        data2 = json.load(f)
    assert data2["page"]["offset"] == 0
    assert len(data2["leads"]) == 1

    # limit > 10000 should be clamped to 100
    _capture_stdout(url_collector.cmd_leads_export, fmt="json", limit=99999, offset=0)
    with open(json_path) as f:
        data3 = json.load(f)
    assert data3["page"]["limit"] == 100


def test_leads_export_deduplicate_authors(tmp_path: Path) -> None:
    """Multiple posts by the same author across platforms should produce one lead per (author, platform)."""
    now = datetime.now(timezone.utc).isoformat()
    _seed_db(
        tmp_path,
        [
            {"author": "Alice", "title": "Post 1", "body": "Text 1", "posted_at": now, "platform": "linkedin"},
            {"author": "Alice", "title": "Post 2", "body": "Text 2", "posted_at": now, "platform": "linkedin"},
            {"author": "Alice", "title": "Post 3", "body": "Text 3", "posted_at": now, "platform": "linkedin"},
        ],
    )
    out = _capture_stdout(url_collector.cmd_leads_export, fmt="csv")
    assert "1 leads" in out  # Alice should appear once, not 3 times


def test_leads_export_contact_extraction_combined(tmp_path: Path) -> None:
    """Contacts from all posts by an author should be combined."""
    now = datetime.now(timezone.utc).isoformat()
    _seed_db(
        tmp_path,
        [
            {
                "author": "Multi Contact",
                "title": "Post 1",
                "body": "Email: contact@example.com Phone: +19876543210",
                "posted_at": now,
            },
            {
                "author": "Multi Contact",
                "title": "Post 2",
                "body": "Telegram: t.me/multicontact WhatsApp: wa.me/12345678901",
                "posted_at": now,
            },
            {
                "author": "Multi Contact",
                "title": "Post 3",
                "body": "Website: https://multicontact.example.com",
                "posted_at": now,
            },
        ],
    )
    out = _capture_stdout(url_collector.cmd_leads_export, fmt="csv")
    assert "1 leads" in out

    csv_path = tmp_path / "reports" / "leads.csv"
    with open(csv_path) as f:
        rows = list(csv.DictReader(f))
    row = rows[0]
    assert "contact@example.com" in row["email"]
    assert "+19876543210" in row["phone"]
    assert "multicontact" in row["telegram"]
    assert "12345678901" in row["whatsapp"]
    assert "multicontact.example.com" in row["website"]


def test_leads_export_social_links_excluded_from_website(tmp_path: Path) -> None:
    """Social media URLs should not appear in the website field."""
    now = datetime.now(timezone.utc).isoformat()
    _seed_db(
        tmp_path,
        [
            {
                "author": "Social User",
                "title": "Post",
                "body": (
                    "Check my site at https://mysite.com "
                    "and https://facebook.com/page "
                    "and https://linkedin.com/in/user "
                    "and https://instagram.com/user"
                ),
                "posted_at": now,
            },
        ],
    )
    out = _capture_stdout(url_collector.cmd_leads_export, fmt="csv")
    assert "1 leads" in out

    csv_path = tmp_path / "reports" / "leads.csv"
    with open(csv_path) as f:
        rows = list(csv.DictReader(f))
    row = rows[0]
    # Only mysite.com should appear; social links are filtered out
    assert "mysite.com" in row["website"]
    assert "facebook.com" not in row["website"]
    assert "linkedin.com" not in row["website"]
    assert "instagram.com" not in row["website"]
    assert "twitter" not in row["website"]
    assert "youtube" not in row["website"]
