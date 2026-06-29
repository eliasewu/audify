#!/usr/bin/env python3
"""
URL-based Page & Group Activity Collector.

Usage:
  python url_collector.py add <url> [--label "My Group"]
  python url_collector.py collect                     # fetch pending/failed URLs
  python url_collector.py collect --all               # fetch ALL tracked URLs (scheduled)
  python url_collector.py collect <url_id>            # fetch a specific URL
  python url_collector.py list                        # list tracked URLs
  python url_collector.py bulk-add <csv_file> [--collect]  # bulk import from CSV
  python url_collector.py leads-export [--format csv|json|md] [--limit N] [--offset N]  # export authors & contacts
  python url_collector.py export [--format csv|json]  # export all posts

  # Provider Directory commands
  python url_collector.py provider add <url> [--label "Company"]
  python url_collector.py provider list
  python url_collector.py provider collect
  python url_collector.py provider manual  # interactive manual entry
  python url_collector.py provider export [--format csv|json|md]

Add LinkedIn pages/groups, Facebook pages/groups, Instagram pages, WhatsApp groups, and
Microsoft Teams groups by URL, then run 'collect' to scrape all publicly-
visible posts and details into the local SQLite database.

Voice/SMS Provider Directory:
  Add URLs of VoIP/SMS provider listing sites (or individual provider
  pages) to collect company names, rates, Telegram/WhatsApp IDs, emails,
  and web addresses into a structured provider directory.

Authentication:
  For public pages, no auth is needed. For restricted content, set cookies:
    python url_collector.py cookies set linkedin 'li_at=...'
    python url_collector.py cookies set facebook 'c_user=...; xs=...'
    python url_collector.py cookies set instagram 'sessionid=...'
    python url_collector.py cookies set teams '...'
    python url_collector.py cookies set facebook_token '<access-token>'
    python url_collector.py cookies set linkedin_token '<access-token>'
    python url_collector.py cookies set teams_token '<access-token>'
  Or set env vars: LINKEDIN_COOKIE, FACEBOOK_COOKIE, INSTAGRAM_COOKIE,
  TEAMS_COOKIE, LINKEDIN_ACCESS_TOKEN, FACEBOOK_ACCESS_TOKEN,
  TEAMS_ACCESS_TOKEN
  (env vars override stored credentials).
  
  Note: Instagram token uses the same FACEBOOK_ACCESS_TOKEN env var;
  the ``instagram_token`` storage key is separate so tokens can be
  configured independently in the dashboard. If only ``facebook_token``
  is set the Instagram scraper falls back to it automatically.
"""

from __future__ import annotations
import csv
import hashlib
import json
import os
import re
import sqlite3
import sys
import textwrap
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from fpdf import FPDF

# ── Config ──────────────────────────────────────────────────────────
REPO_ROOT = Path(__file__).resolve().parent
DATA_DIR = REPO_ROOT / "data"
URLS_DB = DATA_DIR / "urls.db"
REPORTS_DIR = REPO_ROOT / "reports"
COOKIE_FILE = DATA_DIR / "collector_cookies.json"
REPORTS_DIR.mkdir(exist_ok=True)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

REQUEST_TIMEOUT = 20
FETCH_DELAY = 2.0  # seconds between requests

# ── Database helpers ─────────────────────────────────────────────────

def get_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(URLS_DB))
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS tracked_urls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT NOT NULL UNIQUE,
            label TEXT,
            platform TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            last_collected_at TEXT,
            post_count INTEGER DEFAULT 0,
            error_message TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS collected_posts (
            id TEXT PRIMARY KEY,
            url_id INTEGER NOT NULL REFERENCES tracked_urls(id),
            platform TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            author TEXT,
            title TEXT,
            body TEXT,
            post_url TEXT,
            posted_at TEXT,
            collected_at TEXT NOT NULL,
            metadata TEXT DEFAULT '{}'
        );

        CREATE INDEX IF NOT EXISTS idx_posts_url_id ON collected_posts(url_id);
        CREATE INDEX IF NOT EXISTS idx_posts_platform ON collected_posts(platform);
        CREATE INDEX IF NOT EXISTS idx_posts_posted_at ON collected_posts(posted_at);
    """)
    conn.commit()
    conn.close()


# ── URL parsing ──────────────────────────────────────────────────────

def classify_url(url: str) -> dict[str, str]:
    """Parse a URL and determine platform + entity type."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path

    if "linkedin.com" in host:
        if "/groups/" in path:
            return {"platform": "linkedin", "entity_type": "group"}
        elif "/company/" in path or "/school/" in path:
            return {"platform": "linkedin", "entity_type": "page"}
        elif "/in/" in path:
            return {"platform": "linkedin", "entity_type": "profile"}
        else:
            return {"platform": "linkedin", "entity_type": "page"}

    if "facebook.com" in host:
        if "/groups/" in path:
            return {"platform": "facebook", "entity_type": "group"}
        else:
            return {"platform": "facebook", "entity_type": "page"}

    if "teams.microsoft.com" in host or ("microsoft.com" in host and "/teams" in path):
        return {"platform": "teams", "entity_type": "group"}

    if "instagram.com" in host:
        return {"platform": "instagram", "entity_type": "page"}

    if "chat.whatsapp.com" in host:
        return {"platform": "whatsapp", "entity_type": "group"}

    raise ValueError(f"Unsupported URL: only LinkedIn, Facebook, Instagram, WhatsApp, and Microsoft Teams URLs are accepted (got {host})")


def extract_entity_id(url: str, platform: str) -> str:
    """Extract a slug/ID from the URL for display and dedup."""
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    parts = [p for p in path.split("/") if p]
    if platform == "linkedin":
        if len(parts) >= 2:
            return parts[-1]
    if platform == "facebook":
        if len(parts) >= 2:
            return parts[-1]
    if platform == "teams":
        if len(parts) >= 2:
            return parts[-1]
        # Teams URLs often have a tenant + team ID
        for part in parts:
            if len(part) > 20:
                return part[:20]
    if platform == "instagram":
        if len(parts) >= 1:
            return parts[0]  # username is the first path segment
    if platform == "whatsapp":
        if len(parts) >= 1:
            return parts[-1][:22]  # invite code
    return hashlib.md5(url.encode()).hexdigest()[:12]


# ── Cookie storage ──────────────────────────────────────────────────

# Platforms that support cookie-based authentication.
# Map CLI/API platform name -> env var name.
COOKIE_PLATFORMS: dict[str, str] = {
    "linkedin": "LINKEDIN_COOKIE",
    "facebook": "FACEBOOK_COOKIE",
    "instagram": "INSTAGRAM_COOKIE",
    "teams": "TEAMS_COOKIE",
}

# API tokens stored alongside cookies (same file, same load/save paths).
# Keys starting with "api_" are API tokens, not browser cookies.
API_TOKEN_KEYS: dict[str, str] = {
    "facebook_token": "FACEBOOK_ACCESS_TOKEN",
    "instagram_token": "FACEBOOK_ACCESS_TOKEN",  # same env var, separate storage key
    "linkedin_token": "LINKEDIN_ACCESS_TOKEN",
    "teams_token": "TEAMS_ACCESS_TOKEN",
}

FACEBOOK_GRAPH_BASE = "https://graph.facebook.com/v22.0"

LINKEDIN_API_BASE = "https://api.linkedin.com/v2"

# Module-level cache so ``_build_session`` doesn't re-read the file
# for every URL during bulk collection.
_cookie_cache: dict[str, str] | None = None

# Module-level cache for Instagram Business Account lookups so multiple
# Instagram URLs in a single ``collect`` run don't hit /me/accounts
# repeatedly.
_ig_accounts_cache: dict[str, str] | None = None
_ig_accounts_cache_token: str = ""


def _invalidate_cookie_cache() -> None:
    global _cookie_cache, _ig_accounts_cache
    _cookie_cache = None
    _ig_accounts_cache = None


def _load_cookies() -> dict[str, str]:
    """Load stored cookies from the JSON file.

    Returns a dict of ``platform -> cookie_string``.  Environment variables
    always win: if ``LINKEDIN_COOKIE`` is set it replaces whatever is in
    the file.  The file is the persistence layer the dashboard writes to.
    Results are cached at module level until the next ``set`` or ``clear``.
    """
    global _cookie_cache
    if _cookie_cache is not None:
        return dict(_cookie_cache)

    cookies: dict[str, str] = {}
    if COOKIE_FILE.is_file():
        try:
            cookies = json.loads(COOKIE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            cookies = {}
    # Env vars override file
    for platform, env_name in {**COOKIE_PLATFORMS, **API_TOKEN_KEYS}.items():
        env_val = os.environ.get(env_name, "")
        if env_val:
            cookies[platform] = env_val
    _cookie_cache = dict(cookies)
    return cookies


def _save_cookies(cookies: dict[str, str]) -> None:
    """Persist cookies to the JSON file.

    Saves entries for known cookie platforms *and* API token keys.
    Invalidates the module-level cache so the next read picks up the change.
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    valid_keys = set(COOKIE_PLATFORMS) | set(API_TOKEN_KEYS)
    filtered = {k: v for k, v in cookies.items() if k in valid_keys and v}
    COOKIE_FILE.write_text(json.dumps(filtered, indent=2), encoding="utf-8")
    _invalidate_cookie_cache()


def cmd_cookies_list(json_output: bool = False) -> None:
    """Print the current cookie + API token status (masked)."""
    cookies = _load_cookies()
    if json_output:
        status = {}
        all_keys = {**COOKIE_PLATFORMS, **API_TOKEN_KEYS}
        for key, env_name in all_keys.items():
            val = cookies.get(key, "")
            status[key] = {
                "set": bool(val),
                "length": len(val),
                "source": "env" if os.environ.get(env_name, "") else ("file" if val else "none"),
            }
        print(json.dumps(status, indent=2))
        return

    # Cookie platforms first
    for platform, env_name in COOKIE_PLATFORMS.items():
        val = cookies.get(platform, "")
        source = "env" if os.environ.get(env_name, "") else ("file" if val else "none")
        if val:
            masked = val[:8] + "…" + val[-4:] if len(val) > 16 else "***"
            print(f"  {platform:<12} ✅ set ({source}, {len(val)} chars): {masked}")
        else:
            print(f"  {platform:<12} ❌ not set")
    # API tokens
    for token_key, env_name in API_TOKEN_KEYS.items():
        val = cookies.get(token_key, "")
        source = "env" if os.environ.get(env_name, "") else ("file" if val else "none")
        if val:
            masked = val[:8] + "…" + val[-4:] if len(val) > 16 else "***"
            print(f"  {token_key:<12} ✅ set ({source}, {len(val)} chars): {masked}")
        else:
            print(f"  {token_key:<12} ❌ not set")


def cmd_cookies_set(platform: str, value: str = "") -> None:
    """Store a cookie or API token value.

    If ``value`` is empty, reads from stdin instead (the safe path for
    subprocess invocation — avoids exposing secrets on the command line).
    Accepts both ``COOKIE_PLATFORMS`` and ``API_TOKEN_KEYS`` keys.
    """
    valid_keys = set(COOKIE_PLATFORMS) | set(API_TOKEN_KEYS)
    if platform not in valid_keys:
        print(f"Unknown platform: {platform}. Supported: {', '.join(sorted(valid_keys))}")
        sys.exit(1)
    if not value:
        value = sys.stdin.read().strip()
    if not value:
        print("Error: no value provided")
        sys.exit(1)
    cookies = _load_cookies()
    cookies[platform] = value
    _save_cookies(cookies)
    kind = "API token" if platform in API_TOKEN_KEYS else "Cookie"
    print(f"[OK] {kind} for {platform} stored ({len(value)} chars)")


def cmd_cookies_clear(platform: str | None = None) -> None:
    """Remove stored credentials.  Omit platform to clear all."""
    if platform:
        valid_keys = set(COOKIE_PLATFORMS) | set(API_TOKEN_KEYS)
        if platform not in valid_keys:
            print(f"Unknown platform: {platform}")
            sys.exit(1)
        cookies = _load_cookies()
        cookies.pop(platform, None)
        _save_cookies(cookies)
        kind = "API token" if platform in API_TOKEN_KEYS else "Cookie"
        print(f"[OK] {kind} for {platform} cleared")
    else:
        COOKIE_FILE.unlink(missing_ok=True)
        _invalidate_cookie_cache()
        print("[OK] All stored credentials cleared")

def _get_facebook_token() -> str:
    """Return the Facebook access token (env var wins, then stored file)."""
    env_val = os.environ.get("FACEBOOK_ACCESS_TOKEN", "").strip()
    if env_val:
        return env_val
    cookies = _load_cookies()
    return cookies.get("facebook_token", "")


def _get_instagram_token() -> str:
    """Return the Instagram access token (env var wins, then stored file).

    The Instagram Graph API uses the same Facebook access token; this
    helper reads either the dedicated ``instagram_token`` key or falls
    back to the ``facebook_token`` key so users who only configure one
    token still get API coverage for both platforms.
    """
    env_val = os.environ.get("FACEBOOK_ACCESS_TOKEN", "").strip()
    if env_val:
        return env_val
    cookies = _load_cookies()
    return cookies.get("instagram_token", "") or cookies.get("facebook_token", "")


def _get_linkedin_token() -> str:
    """Return the LinkedIn access token (env var wins, then stored file)."""
    env_val = os.environ.get("LINKEDIN_ACCESS_TOKEN", "").strip()
    if env_val:
        return env_val
    cookies = _load_cookies()
    return cookies.get("linkedin_token", "")


def _get_teams_token() -> str:
    """Return the Teams access token (env var wins, then stored file)."""
    env_val = os.environ.get("TEAMS_ACCESS_TOKEN", "").strip()
    if env_val:
        return env_val
    cookies = _load_cookies()
    return cookies.get("teams_token", "")


def _extract_facebook_id(url: str) -> str:
    """Extract a page/group ID from a Facebook URL for Graph API use."""
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    parts = [p for p in path.split("/") if p]
    # Handle profile.php?id=12345
    if "profile.php" in path:
        qs = parsed.query
        for pair in qs.split("&"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                if k == "id":
                    return v
    # /groups/12345/ or /SomePageName
    if parts:
        # Skip well-known path segments
        skip = {"groups", "pages", "profile.php", "people", "permalink"}
        for p in parts:
            if p.lower() not in skip:
                return p
    if parts:
        return parts[-1]
    return hashlib.md5(url.encode()).hexdigest()[:12]


def scrape_facebook_page_api(access_token: str, url: str) -> dict[str, Any]:
    """Scrape a Facebook page using the Graph API with an access token.

    Queries ``/{page_id}/posts`` and returns structured post data.
    Falls back gracefully on any API error.
    """
    page_id = _extract_facebook_id(url)
    posts: list[dict] = []
    try:
        api_url = f"{FACEBOOK_GRAPH_BASE}/{page_id}/posts"
        params: dict[str, str | int] = {
            "fields": "id,message,created_time,permalink_url,from",
            "limit": 50,
        }
        headers = {"Authorization": f"Bearer {access_token}"}
        next_url: str | None = api_url
        pages = 0
        while next_url and pages < 10:
            resp = requests.get(next_url, params=params if next_url == api_url else None,
                                headers=headers, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200:
                error_msg = f"Graph API returned {resp.status_code}"
                try:
                    err_data = resp.json()
                    error_msg = err_data.get("error", {}).get("message", error_msg)
                except Exception:
                    pass
                if pages == 0:
                    return {"success": False, "error": error_msg, "posts": [], "posts_found": 0}
                break  # error on later pages — keep what we have

            data = resp.json()
            for post in data.get("data", []):
                author = post.get("from", {}).get("name", "Page")
                author_id = post.get("from", {}).get("id", "")
                body = post.get("message", "")
                if not body:
                    continue
                posts.append({
                    "author": author,
                    "title": body[:120],
                    "body": body,
                    "post_url": post.get("permalink_url", url),
                    "posted_at": post.get("created_time", datetime.now(timezone.utc).isoformat()),
                    "metadata": {
                        "source": "graph_api",
                        "author_id": author_id,
                        "graph_post_id": post.get("id", ""),
                    },
                })

            next_url = data.get("paging", {}).get("next")
            pages += 1
            if next_url:
                time.sleep(1)  # polite delay between paginated requests

        return {
            "success": True,
            "posts_found": len(posts),
            "posts": posts,
            "auth_required": False,
        }
    except requests.RequestException as e:
        return {"success": False, "error": str(e), "posts": [], "posts_found": 0}


def scrape_facebook_group_api(access_token: str, url: str) -> dict[str, Any]:
    """Scrape a Facebook group using the Graph API with an access token.

    Groups require ``groups_access_member_info`` permission.
    Queries ``/{group_id}/feed``.
    """
    group_id = _extract_facebook_id(url)
    posts: list[dict] = []
    try:
        api_url = f"{FACEBOOK_GRAPH_BASE}/{group_id}/feed"
        params: dict[str, str | int] = {
            "fields": "id,message,created_time,permalink_url,from",
            "limit": 50,
        }
        headers = {"Authorization": f"Bearer {access_token}"}
        next_url: str | None = api_url
        pages = 0
        while next_url and pages < 10:
            resp = requests.get(next_url, params=params if next_url == api_url else None,
                                headers=headers, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200:
                error_msg = f"Graph API returned {resp.status_code}"
                try:
                    err_data = resp.json()
                    error_msg = err_data.get("error", {}).get("message", error_msg)
                except Exception:
                    pass
                if pages == 0:
                    return {"success": False, "error": error_msg, "posts": [], "posts_found": 0}
                break

            data = resp.json()
            for post in data.get("data", []):
                author = post.get("from", {}).get("name", "Group Member")
                author_id = post.get("from", {}).get("id", "")
                body = post.get("message", "")
                if not body:
                    continue
                posts.append({
                    "author": author,
                    "title": body[:120],
                    "body": body,
                    "post_url": post.get("permalink_url", url),
                    "posted_at": post.get("created_time", datetime.now(timezone.utc).isoformat()),
                    "metadata": {
                        "source": "graph_api",
                        "author_id": author_id,
                        "graph_post_id": post.get("id", ""),
                    },
                })

            next_url = data.get("paging", {}).get("next")
            pages += 1
            if next_url:
                time.sleep(1)

        return {
            "success": True,
            "posts_found": len(posts),
            "posts": posts,
            "auth_required": False,
        }
    except requests.RequestException as e:
        return {"success": False, "error": str(e), "posts": [], "posts_found": 0}


def _try_fb_api_first(scraper, url: str) -> dict[str, Any] | None:
    """Try the Graph API before falling back to HTML scraping.

    Returns the API result dict on success (even 0 posts), or None if the
    token is missing or the API call failed, signalling the caller to use
    the HTML scraper instead.
    """
    token = _get_facebook_token()
    if not token:
        return None
    result = scraper(token, url)
    if result["success"]:
        return result
    # API failed — fall through to HTML
    return None


def _extract_linkedin_org_vanity(url: str) -> str:
    """Extract the organization vanity name from a LinkedIn company URL."""
    parsed = urlparse(url)
    path = parsed.path.strip("/")
    parts = [p for p in path.split("/") if p]
    # URL patterns: /company/{vanity}, /school/{vanity}
    skip = {"company", "school", "posts", "about", "people", "jobs"}
    for p in parts:
        if p.lower() not in skip:
            return p
    return parts[-1] if parts else ""


def _lookup_linkedin_org_id(access_token: str, vanity_name: str) -> str:
    """Look up a LinkedIn organization ID from its vanity name.

    Calls ``/organizations?q=vanityName&vanityName={name}``. Returns the
    organization ID string on success, empty string on failure.
    """
    try:
        resp = requests.get(
            f"{LINKEDIN_API_BASE}/organizations",
            headers={
                "Authorization": f"Bearer {access_token}",
                "X-Restli-Protocol-Version": "2.0.0",
            },
            params={"q": "vanityName", "vanityName": vanity_name},
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return ""
        data = resp.json()
        elements = data.get("elements", [])
        if elements:
            return elements[0].get("id", "")
        return ""
    except (requests.RequestException, json.JSONDecodeError, KeyError, IndexError):
        return ""


def scrape_linkedin_page_api(access_token: str, url: str) -> dict[str, Any]:
    """Scrape a LinkedIn company page using the LinkedIn API.

    Looks up the organization ID from the vanity name in the URL, then
    queries ``/organizations/{org_id}/ugcPosts`` for recent posts.
    Requires the ``r_organization_social`` OAuth scope.

    Falls back gracefully on any API error — the caller can then use
    the HTML scraper.
    """
    vanity = _extract_linkedin_org_vanity(url)
    if not vanity:
        return {"success": False, "error": "Could not extract organization name from URL", "posts": [], "posts_found": 0}

    org_id = _lookup_linkedin_org_id(access_token, vanity)
    if not org_id:
        return {
            "success": False,
            "error": f"Organization '{vanity}' not found via LinkedIn API. "
                     "Ensure the token has the r_organization_social scope.",
            "posts": [],
            "posts_found": 0,
        }

    posts: list[dict] = []
    try:
        api_url = f"{LINKEDIN_API_BASE}/organizations/{org_id}/ugcPosts"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "X-Restli-Protocol-Version": "2.0.0",
        }
        params: dict[str, str | int] = {
            "q": "authors",
            "authors": f"List({org_id})",
            "count": 50,
        }
        resp = requests.get(api_url, headers=headers, params=params, timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            error_msg = f"LinkedIn API returned {resp.status_code}"
            try:
                err_data = resp.json()
                error_msg = err_data.get("message", error_msg)
            except Exception:
                pass
            return {"success": False, "error": error_msg, "posts": [], "posts_found": 0}

        data = resp.json()
        for item in data.get("elements", []):
            author = item.get("author", "")
            # Extract body from specificContent → commentary → text
            specific = item.get("specificContent", {}).get("com.linkedin.ugc.ShareContent", {})
            share_commentary = specific.get("shareCommentary", {})
            body = share_commentary.get("text", "")
            if not body:
                body = specific.get("shareMediaCategory", "") or "(media post)"
            created_ms = item.get("created", {}).get("time", 0)
            posted_at = datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc).isoformat() if created_ms else datetime.now(timezone.utc).isoformat()
            posts.append({
                "author": author or vanity,
                "title": body[:120] if body else "LinkedIn Post",
                "body": body,
                "post_url": url,
                "posted_at": posted_at,
                "metadata": {
                    "source": "linkedin_api",
                    "org_id": org_id,
                    "ugc_id": item.get("id", ""),
                },
            })

        return {
            "success": True,
            "posts_found": len(posts),
            "posts": posts,
            "auth_required": False,
        }
    except requests.RequestException as e:
        return {"success": False, "error": str(e), "posts": [], "posts_found": 0}


def _try_linkedin_api_first(scraper, url: str) -> dict[str, Any] | None:
    """Try the LinkedIn API before falling back to HTML scraping.

    Returns the API result dict on success (even 0 posts), or None if the
    token is missing or the API call failed, signalling the caller to use
    the HTML scraper instead.
    """
    token = _get_linkedin_token()
    if not token:
        return None
    result = scraper(token, url)
    if result["success"]:
        return result
    # API failed — fall through to HTML
    return None


def _lookup_instagram_business_accounts(access_token: str) -> dict[str, str]:
    """Find Instagram Business Account IDs connected to the user's Facebook Pages.

    Calls ``/me/accounts`` to get the list of Facebook Pages, then for
    each page requests ``?fields=instagram_business_account``. Returns a
    dict mapping Instagram username → business-account-id for any page
    that has a linked Instagram account.

    Results are cached at module level until the token changes or
    credentials are saved/cleared, so multiple Instagram URLs in a
    single ``collect`` run don't hit the Graph API repeatedly.

    Only works for Instagram Business / Creator accounts connected to a
    Facebook Page the token owner manages. Returns an empty dict on any error.
    """
    global _ig_accounts_cache, _ig_accounts_cache_token
    if _ig_accounts_cache is not None and _ig_accounts_cache_token == access_token:
        return dict(_ig_accounts_cache)

    accounts: dict[str, str] = {}
    try:
        resp = requests.get(
            f"{FACEBOOK_GRAPH_BASE}/me/accounts",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"fields": "id,name,instagram_business_account"},
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return accounts
        data = resp.json()
        for page in data.get("data", []):
            ig = page.get("instagram_business_account", {})
            if isinstance(ig, dict) and ig.get("id"):
                ig_id = ig["id"]
                # Fetch the Instagram account username
                try:
                    ig_resp = requests.get(
                        f"{FACEBOOK_GRAPH_BASE}/{ig_id}",
                        headers={"Authorization": f"Bearer {access_token}"},
                        params={"fields": "username"},
                        timeout=REQUEST_TIMEOUT,
                    )
                    if ig_resp.status_code == 200:
                        ig_data = ig_resp.json()
                        username = ig_data.get("username", "")
                        if username:
                            accounts[username.lower()] = ig_id
                except requests.RequestException:
                    pass
        _ig_accounts_cache = dict(accounts)
        _ig_accounts_cache_token = access_token
        return accounts
    except (requests.RequestException, json.JSONDecodeError, KeyError):
        return accounts


def _extract_instagram_username(url: str) -> str:
    """Extract the Instagram username from a URL."""
    parsed = urlparse(url)
    path = parsed.path.strip("/")
    parts = [p for p in path.split("/") if p]
    if parts:
        # Skip known path segments like /p/, /reel/, /stories/
        skip = {"p", "reel", "stories", "explore", "accounts"}
        for p in parts:
            if p.lower() not in skip:
                return p
    return parts[0] if parts else ""


def scrape_instagram_page_api(access_token: str, url: str) -> dict[str, Any]:
    """Scrape an Instagram Business page using the Instagram Graph API.

    Requires a Facebook access token and an Instagram Business / Creator
    account connected to a Facebook Page the token owner manages. Looks
    up the Instagram Business Account ID from the username in the URL,
    then queries ``/{ig-account-id}/media`` for recent posts.

    Falls back gracefully on any API error — the caller can then use
    the HTML scraper.
    """
    username = _extract_instagram_username(url).lower()
    if not username:
        return {"success": False, "error": "Could not extract username from URL", "posts": [], "posts_found": 0}

    accounts = _lookup_instagram_business_accounts(access_token)
    ig_id = accounts.get(username)
    if not ig_id:
        return {
            "success": False,
            "error": f"Instagram account '{username}' not found in your connected Business accounts. "
                     "Ensure the account is a Business/Creator account linked to a Facebook Page you manage.",
            "posts": [],
            "posts_found": 0,
        }

    posts: list[dict] = []
    try:
        api_url = f"{FACEBOOK_GRAPH_BASE}/{ig_id}/media"
        params: dict[str, str | int] = {
            "fields": "id,caption,media_type,media_url,permalink,timestamp,username",
            "limit": 50,
        }
        headers = {"Authorization": f"Bearer {access_token}"}
        next_url: str | None = api_url
        pages = 0
        while next_url and pages < 10:
            resp = requests.get(next_url, params=params if next_url == api_url else None,
                                headers=headers, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200:
                error_msg = f"Graph API returned {resp.status_code}"
                try:
                    err_data = resp.json()
                    error_msg = err_data.get("error", {}).get("message", error_msg)
                except Exception:
                    pass
                if pages == 0:
                    return {"success": False, "error": error_msg, "posts": [], "posts_found": 0}
                break

            data = resp.json()
            for media in data.get("data", []):
                author = media.get("username", username)
                caption = media.get("caption", "")
                permalink = media.get("permalink", url)
                timestamp = media.get("timestamp", datetime.now(timezone.utc).isoformat())
                posts.append({
                    "author": author,
                    "title": (caption[:120] if caption else f"{media.get('media_type', 'Post')} {media.get('id', '')}"),
                    "body": caption or f"({media.get('media_type', 'post')})",
                    "post_url": permalink,
                    "posted_at": timestamp,
                    "metadata": {
                        "source": "instagram_graph_api",
                        "ig_media_id": media.get("id", ""),
                        "media_type": media.get("media_type", ""),
                        "media_url": media.get("media_url", ""),
                    },
                })

            next_url = data.get("paging", {}).get("next")
            pages += 1
            if next_url:
                time.sleep(1)

        return {
            "success": True,
            "posts_found": len(posts),
            "posts": posts,
            "auth_required": False,
        }
    except requests.RequestException as e:
        return {"success": False, "error": str(e), "posts": [], "posts_found": 0}


def _try_ig_api_first(url: str) -> dict[str, Any] | None:
    """Try the Instagram Graph API before falling back to HTML scraping.

    Returns the API result dict on success (even 0 posts), or None if the
    token is missing or the API call failed, signalling the caller to use
    the HTML scraper instead.
    """
    token = _get_instagram_token()
    if not token:
        return None
    result = scrape_instagram_page_api(token, url)
    if result["success"]:
        return result
    # API failed — fall through to HTML
    return None

    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "DNT": "1",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
    })

    # Load stored cookies (env vars take priority in _load_cookies)
    stored_cookies = _load_cookies()

    if platform == "linkedin":
        cookie = stored_cookies.get("linkedin", "")
        if cookie:
            for pair in cookie.split(";"):
                if "=" in pair:
                    k, v = pair.strip().split("=", 1)
                    session.cookies.set(k.strip(), v.strip())

    if platform == "facebook":
        cookie = stored_cookies.get("facebook", "")
        if cookie:
            for pair in cookie.split(";"):
                if "=" in pair:
                    k, v = pair.strip().split("=", 1)
                    session.cookies.set(k.strip(), v.strip())

    if platform == "teams":
        cookie = stored_cookies.get("teams", "")
        if cookie:
            for pair in cookie.split(";"):
                if "=" in pair:
                    k, v = pair.strip().split("=", 1)
                    session.cookies.set(k.strip(), v.strip())

    if platform == "instagram":
        cookie = stored_cookies.get("instagram", "")
        if cookie:
            for pair in cookie.split(";"):
                if "=" in pair:
                    k, v = pair.strip().split("=", 1)
                    session.cookies.set(k.strip(), v.strip())

    if platform == "whatsapp":
        # WhatsApp invite preview pages are public; use a mobile UA for
        # a lighter response (the desktop page still works but is heavier).
        session.headers["User-Agent"] = (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 "
            "Mobile/15E148 Safari/604.1"
        )

    return session


def _post_id(title: str, author: str, posted_at: str, platform: str) -> str:
    raw = f"{platform}|{author}|{posted_at}|{title}"
    return hashlib.sha256(raw.encode()).hexdigest()


def scrape_linkedin_page(session: requests.Session, url: str) -> dict[str, Any]:
    """Scrape a LinkedIn company/school page for public posts.

    Tries the LinkedIn API first when an access token is configured;
    falls back to HTML scraping with cookies otherwise.
    """
    # Try LinkedIn API first
    api_result = _try_linkedin_api_first(scrape_linkedin_page_api, url)
    if api_result is not None:
        return api_result

    # HTML scraping fallback
    posts: list[dict] = []
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")

        # Look for posts in the page HTML
        # LinkedIn renders content in <article> tags or data attributes
        articles = soup.find_all("article") or []
        for art in articles:
            text = art.get_text(separator=" ", strip=True)
            if not text or len(text) < 20:
                continue

            # Try to find structured data
            author_el = art.find(attrs={"data-urn": True}) or art.find("a", href=re.compile(r"/in/"))
            author = author_el.get_text(strip=True) if author_el else "Unknown"

            # Extract author profile URL (lead data)
            author_profile = ""
            if author_el and author_el.get("href"):
                href = author_el["href"]
                author_profile = f"https://www.linkedin.com{href}" if href.startswith("/") else href

            # Extract links
            link_el = art.find("a", href=re.compile(r"/feed/update/|/posts/"))
            post_url = ""
            if link_el and link_el.get("href"):
                href = link_el["href"]
                post_url = f"https://www.linkedin.com{href}" if href.startswith("/") else href

            # Extract headline/subtitle from author area (lead data)
            headline_el = art.find(["span", "div"], class_=re.compile(r"headline|title|subtitle", re.I))
            headline = headline_el.get_text(strip=True) if headline_el else ""

            posts.append({
                "author": author,
                "title": text[:120],
                "body": text,
                "post_url": post_url,
                "posted_at": datetime.now(timezone.utc).isoformat(),
                "metadata": {
                    "author_profile": author_profile,
                    "author_headline": headline,
                },
            })

        # If no articles found, try generic content extraction
        if not posts:
            # Extract meta description as a summary
            meta_desc = soup.find("meta", attrs={"name": "description"})
            desc = meta_desc["content"] if meta_desc else ""
            og_title = soup.find("meta", property="og:title")
            title = og_title["content"] if og_title else soup.title.string if soup.title else ""

            resp_text = resp.text[:20000]

            # Look for embedded JSON data that LinkedIn uses
            json_pattern = re.findall(r'\{[^}]*"text"[^}]*\}', resp_text)
            for match in json_pattern[:50]:
                try:
                    data = json.loads(match)
                    if "text" in data and len(data.get("text", "")) > 30:
                        posts.append({
                            "author": "LinkedIn Member",
                            "title": data["text"][:120],
                            "body": data["text"],
                            "post_url": "",
                            "posted_at": datetime.now(timezone.utc).isoformat(),
                        })
                except (json.JSONDecodeError, KeyError):
                    continue

        return {
            "success": True,
            "posts_found": len(posts),
            "posts": posts,
            "auth_required": len(posts) == 0 and "sign-in" in resp.text.lower(),
        }

    except requests.RequestException as e:
        return {"success": False, "error": str(e), "posts": [], "posts_found": 0}


def scrape_linkedin_group(session: requests.Session, url: str) -> dict[str, Any]:
    """Scrape a LinkedIn group page. May require auth."""
    # Ensure the URL ends with the posts/feed view
    url = url.rstrip("/")
    attempts = [url, url + "/posts/", url + "/about/"]
    posts: list[dict] = []
    auth_required = False

    for attempt_url in attempts:
        try:
            resp = session.get(attempt_url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            html = resp.text
            soup = BeautifulSoup(html, "lxml")

            # Check if redirected to login
            if "sign-in" in html.lower() or "login" in html.lower():
                auth_required = True

            # Extract feed content
            feed_items = soup.find_all(attrs={"data-activity-urn": True})
            if not feed_items:
                feed_items = soup.find_all("article") or []

            for item in feed_items:
                text = item.get_text(separator=" ", strip=True)
                if not text or len(text) < 15:
                    continue
                author_el = item.find("a", href=re.compile(r"/in/"))
                author = author_el.get_text(strip=True) if author_el else "Group Member"

                # Extract author profile URL (lead data)
                author_profile = ""
                if author_el and author_el.get("href"):
                    href = author_el["href"]
                    author_profile = f"https://www.linkedin.com{href}" if href.startswith("/") else href

                posts.append({
                    "author": author,
                    "title": text[:120],
                    "body": text,
                    "post_url": attempt_url,
                    "posted_at": datetime.now(timezone.utc).isoformat(),
                    "metadata": {"author_profile": author_profile},
                })

            if posts:
                break

        except requests.RequestException:
            continue

    return {
        "success": True,
        "posts_found": len(posts),
        "posts": posts,
        "auth_required": auth_required,
    }


def scrape_facebook_page(session: requests.Session, url: str) -> dict[str, Any]:
    """Scrape a Facebook page for public posts.

    Tries the Graph API first when an access token is configured;
    falls back to HTML scraping with cookies otherwise.
    """
    # Try Graph API first
    api_result = _try_fb_api_first(scrape_facebook_page_api, url)
    if api_result is not None:
        return api_result

    # HTML scraping fallback
    posts: list[dict] = []
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        resp.raise_for_status()
        html = resp.text
        soup = BeautifulSoup(html, "lxml")

        # Facebook renders posts in various containers
        # Look for post content in divs with role="article"
        articles = soup.find_all(attrs={"role": "article"}) or []
        if not articles:
            articles = soup.find_all("div", class_=re.compile(r"usercontent|story_body|post")) or []
        if not articles:
            articles = soup.find_all("article") or []

        for art in articles:
            text = art.get_text(separator=" ", strip=True)
            if not text or len(text) < 15:
                continue

            # Try to extract author name from Facebook post attribution
            author_el = art.find("a", href=re.compile(r"/(profile\.php\?id=|groups/|people/)")) or \
                        art.find("a", attrs={"aria-label": True}) or \
                        art.find("strong")
            author = author_el.get_text(strip=True) if author_el else "Page Owner"
            author_profile = author_el.get("href", "") if author_el else ""
            if author_profile and not author_profile.startswith("http"):
                author_profile = f"https://www.facebook.com{author_profile}"

            posts.append({
                "author": author,
                "title": text[:120],
                "body": text,
                "post_url": url,
                "posted_at": datetime.now(timezone.utc).isoformat(),
                "metadata": {"author_profile": author_profile},
            })

        # Extract structured data from meta tags
        if not posts:
            meta_desc = soup.find("meta", attrs={"name": "description"})
            if meta_desc and meta_desc.get("content", "").strip():
                desc = meta_desc["content"].strip()
                posts.append({
                    "author": "Page",
                    "title": desc[:120],
                    "body": desc,
                    "post_url": url,
                    "posted_at": datetime.now(timezone.utc).isoformat(),
                })

        auth_required = "login" in html.lower() and len(posts) == 0

        return {
            "success": True,
            "posts_found": len(posts),
            "posts": posts,
            "auth_required": auth_required,
        }

    except requests.RequestException as e:
        return {"success": False, "error": str(e), "posts": [], "posts_found": 0}


def scrape_facebook_group(session: requests.Session, url: str) -> dict[str, Any]:
    """Scrape a Facebook group. Groups are mostly private; cookies needed.

    Tries the Graph API first when an access token is configured;
    falls back to HTML scraping with cookies otherwise.
    """
    # Try Graph API first
    api_result = _try_fb_api_first(scrape_facebook_group_api, url)
    if api_result is not None:
        return api_result

    # HTML scraping fallback
    posts: list[dict] = []
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        resp.raise_for_status()
        html = resp.text
        soup = BeautifulSoup(html, "lxml")

        articles = soup.find_all(attrs={"role": "article"}) or []
        for art in articles:
            text = art.get_text(separator=" ", strip=True)
            if not text or len(text) < 15:
                continue

            # Extract author from Facebook group post
            author_el = art.find("a", href=re.compile(r"/(profile\.php\?id=|groups/|people/)")) or \
                        art.find("strong")
            author = author_el.get_text(strip=True) if author_el else "Group Member"
            author_profile = author_el.get("href", "") if author_el else ""
            if author_profile and not author_profile.startswith("http"):
                author_profile = f"https://www.facebook.com{author_profile}"

            posts.append({
                "author": author,
                "title": text[:120],
                "body": text,
                "post_url": url,
                "posted_at": datetime.now(timezone.utc).isoformat(),
                "metadata": {"author_profile": author_profile},
            })

        auth_required = ("login" in html.lower() or "sign up" in html.lower()) and len(posts) == 0

        return {
            "success": True,
            "posts_found": len(posts),
            "posts": posts,
            "auth_required": auth_required,
        }

    except requests.RequestException as e:
        return {"success": False, "error": str(e), "posts": [], "posts_found": 0}


def scrape_teams_group(session: requests.Session, url: str) -> dict[str, Any]:
    """Scrape a Microsoft Teams group. Always requires authentication."""
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        resp.raise_for_status()
        html = resp.text

        # Teams is always behind auth — check if we got a login page
        if "login.microsoftonline.com" in resp.url.lower() or "login" in html.lower():
            return {
                "success": True,
                "posts_found": 0,
                "posts": [],
                "auth_required": True,
            }

        soup = BeautifulSoup(html, "lxml")
        posts: list[dict] = []

        # Teams web client renders messages in various containers
        selectors: list[dict[str, Any]] = [
            {"role": "article"},
            {"data-message-id": True},
        ]
        for attrs in selectors:
            items = soup.find_all(attrs=attrs) or []
            for item in items:
                text = item.get_text(separator=" ", strip=True)
                if not text or len(text) < 10:
                    continue
                posts.append({
                    "author": "Team Member",
                    "title": text[:120],
                    "body": text,
                    "post_url": url,
                    "posted_at": datetime.now(timezone.utc).isoformat(),
                })
            if posts:
                break

        # Also try div-based selectors
        if not posts:
            for div in soup.find_all("div", class_=re.compile(r"message|chat-message|thread")) or []:
                text = div.get_text(separator=" ", strip=True)
                if not text or len(text) < 10:
                    continue
                posts.append({
                    "author": "Team Member",
                    "title": text[:120],
                    "body": text,
                    "post_url": url,
                    "posted_at": datetime.now(timezone.utc).isoformat(),
                })

        return {
            "success": True,
            "posts_found": len(posts),
            "posts": posts,
            "auth_required": len(posts) == 0,
        }

    except requests.RequestException as e:
        return {"success": False, "error": str(e), "posts": [], "posts_found": 0}


def scrape_instagram_page(session: requests.Session, url: str) -> dict[str, Any]:
    """Scrape a public Instagram page for posts, captions, and author info.

    Tries the Instagram Graph API first when an access token is configured
    and the page is a Business/Creator account linked to a managed Facebook
    Page; falls back to HTML scraping (JSON-LD, embedded JSON, meta tags).
    """
    # Try Graph API first
    api_result = _try_ig_api_first(url)
    if api_result is not None:
        return api_result

    # HTML scraping fallback
    posts: list[dict] = []
    try:
        # Use a mobile user-agent for lighter Instagram pages
        mobile_headers = dict(session.headers)
        mobile_headers["User-Agent"] = (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 "
            "Mobile/15E148 Safari/604.1"
        )
        resp = session.get(url, headers=mobile_headers, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        resp.raise_for_status()
        html = resp.text
        soup = BeautifulSoup(html, "lxml")

        # --- Strategy 1: JSON-LD structured data ---
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "")
                if isinstance(data, dict):
                    # Instagram profile page JSON-LD
                    if data.get("@type") == "ProfilePage":
                        author_name = data.get("name", "")
                        description = data.get("description", "")
                        if description:
                            posts.append({
                                "author": author_name or "Instagram User",
                                "title": (description[:120] if description else "Profile"),
                                "body": description,
                                "post_url": url,
                                "posted_at": datetime.now(timezone.utc).isoformat(),
                                "metadata": {"source": "json-ld"},
                            })
                    # Individual post/article JSON-LD
                    if data.get("@type") in ("Article", "SocialMediaPosting"):
                        headline = data.get("headline", "") or data.get("name", "")
                        article_body = data.get("articleBody", "") or data.get("description", "")
                        author_info = data.get("author", {})
                        author = author_info.get("name", "") if isinstance(author_info, dict) else "Instagram User"
                        date_published = data.get("datePublished", "")
                        post_url_raw = data.get("url", "") or data.get("mainEntityOfPage", {}).get("@id", "")
                        if headline or article_body:
                            posts.append({
                                "author": author,
                                "title": headline[:120] if headline else article_body[:120],
                                "body": article_body or headline,
                                "post_url": post_url_raw or url,
                                "posted_at": date_published or datetime.now(timezone.utc).isoformat(),
                                "metadata": {"source": "json-ld"},
                            })
            except (json.JSONDecodeError, TypeError, AttributeError):
                continue

        # --- Strategy 2: Embedded JSON in script tags ---
        if not posts:
            for script in soup.find_all("script"):
                text = script.string or ""
                if not text:
                    continue
                # Look for window._sharedData or window.__INITIAL_STATE__
                for prefix in ("window._sharedData = ", "window.__INITIAL_STATE__ = "):
                    if prefix in text:
                        try:
                            idx = text.index(prefix) + len(prefix)
                            # Extract JSON object (naïve but works for top-level)
                            json_str = text[idx:].strip().rstrip(";")
                            data = json.loads(json_str)

                            # Traverse common Instagram data paths
                            user = None
                            if "entry_data" in data:
                                for page in data["entry_data"].get("ProfilePage", []):
                                    user = page.get("graphql", {}).get("user", {})
                                    if user:
                                        break
                            if not user and "config" in data:
                                user = data.get("config", {}).get("viewer", {})

                            if user:
                                # Profile-level info
                                bio = user.get("biography", "") or user.get("description", "")
                                username = user.get("username", "") or user.get("full_name", "")
                                if bio:
                                    posts.append({
                                        "author": username or "Instagram User",
                                        "title": bio[:120],
                                        "body": bio,
                                        "post_url": url,
                                        "posted_at": datetime.now(timezone.utc).isoformat(),
                                        "metadata": {"source": "sharedData"},
                                    })

                                # Edge media (posts)
                                media_edges = (
                                    user.get("edge_owner_to_timeline_media", {})
                                    .get("edges", [])
                                ) or user.get("edge_web_feed_timeline", {}).get("edges", [])
                                for edge in media_edges:
                                    node = edge.get("node", {})
                                    caption_edges = node.get("edge_media_to_caption", {}).get("edges", [])
                                    caption = caption_edges[0]["node"]["text"] if caption_edges else ""
                                    shortcode = node.get("shortcode", "")
                                    taken_at = node.get("taken_at_timestamp", 0)
                                    posted_at = (
                                        datetime.fromtimestamp(taken_at, tz=timezone.utc).isoformat()
                                        if taken_at else datetime.now(timezone.utc).isoformat()
                                    )
                                    post_url_media = f"https://www.instagram.com/p/{shortcode}/" if shortcode else url
                                    posts.append({
                                        "author": username or "Instagram User",
                                        "title": (caption[:120] if caption else f"Post {shortcode}"),
                                        "body": caption or "(image/video post)",
                                        "post_url": post_url_media,
                                        "posted_at": posted_at,
                                        "metadata": {"source": "sharedData", "shortcode": shortcode},
                                    })
                            break  # found one embedded source, stop scanning
                        except (json.JSONDecodeError, KeyError, IndexError, TypeError):
                            continue

        # --- Strategy 3: HTML meta tags fallback ---
        if not posts:
            og_title = soup.find("meta", property="og:title")
            og_desc = soup.find("meta", property="og:description")
            title = og_title["content"] if og_title else ""
            desc = og_desc["content"] if og_desc else ""
            if title or desc:
                posts.append({
                    "author": "Instagram User",
                    "title": (title or desc)[:120],
                    "body": desc or title,
                    "post_url": url,
                    "posted_at": datetime.now(timezone.utc).isoformat(),
                    "metadata": {"source": "meta-tags"},
                })

        auth_required = "login" in html.lower() and len(posts) == 0

        return {
            "success": True,
            "posts_found": len(posts),
            "posts": posts,
            "auth_required": auth_required,
        }

    except requests.RequestException as e:
        return {"success": False, "error": str(e), "posts": [], "posts_found": 0}


def scrape_whatsapp_group(session: requests.Session, url: str) -> dict[str, Any]:
    """Scrape a WhatsApp group invite link preview page.

    WhatsApp invite links (``https://chat.whatsapp.com/<code>``) show a
    public preview page before the user joins. This scraper extracts:
    - Group name (from ``<title>``, OG meta, or heading)
    - Group description (from OG description or body text)
    - Group icon URL (from OG image or ``<img>`` tag)
    - Approximate member count (from text like "15 members")

    No authentication is required for the preview page.
    """
    posts: list[dict] = []
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        resp.raise_for_status()
        html = resp.text
        soup = BeautifulSoup(html, "lxml")

        # Check if the invite link is still valid
        if "invite not found" in html.lower() or "this link has been revoked" in html.lower():
            return {
                "success": True,
                "posts_found": 0,
                "posts": [],
                "auth_required": False,
                "error": "Invite link is invalid or has been revoked",
            }

        # --- Extract group metadata ---
        group_name = ""
        group_desc = ""
        icon_url = ""
        member_count = ""

        # Strategy 1: OG / meta tags
        og_title = soup.find("meta", property="og:title")
        if og_title:
            title_text = og_title.get("content", "")
            # WhatsApp OG title is often "WhatsApp Group Invite" — skip if generic
            if title_text and "whatsapp" not in title_text.lower():
                group_name = title_text

        og_desc = soup.find("meta", property="og:description")
        if og_desc:
            desc_text = og_desc.get("content", "")
            if desc_text and "whatsapp group" not in desc_text.lower():
                group_desc = desc_text
            # Sometimes the description line contains the member count
            member_match = re.search(r'(\d+[\d,]*)\s+members?', desc_text, re.I)
            if member_match:
                member_count = member_match.group(1)

        og_image = soup.find("meta", property="og:image")
        if og_image:
            icon_url = og_image.get("content", "")

        # Strategy 2: HTML heading / title tag
        if not group_name:
            page_title = soup.find("title")
            if page_title:
                raw = page_title.get_text(strip=True)
                # Strip "WhatsApp" prefix if present
                if "whatsapp" in raw.lower():
                    raw = re.sub(r'(?i)whatsapp\s*[-–:]*\s*', '', raw).strip()
                if raw:
                    group_name = raw

        # Strategy 3: Heading elements on the page
        if not group_name:
            for h in soup.find_all(["h1", "h2", "h3"]):
                text = h.get_text(strip=True)
                if text and len(text) > 2 and "whatsapp" not in text.lower():
                    group_name = text
                    break

        # Strategy 4: Extract member count from visible page text
        if not member_count:
            page_text = soup.get_text(separator=" ", strip=True)
            member_match = re.search(r'(\d+[\d,]*)\s+members?', page_text, re.I)
            if member_match:
                member_count = member_match.group(1)

        # Strategy 5: Extract group icon from <img> tags
        if not icon_url:
            for img in soup.find_all("img"):
                src = img.get("src", "")
                if src and ("whatsapp" in src.lower() or "group" in src.lower() or "icon" in src.lower()):
                    icon_url = src
                    break

        # --- Build the post entry ---
        if group_name or group_desc:
            body_parts: list[str] = []
            if group_name:
                body_parts.append(f"Group: {group_name}")
            if group_desc:
                body_parts.append(f"Description: {group_desc}")
            if member_count:
                body_parts.append(f"Members: {member_count}")
            if icon_url:
                body_parts.append(f"Icon: {icon_url}")

            posts.append({
                "author": "WhatsApp Group",
                "title": group_name[:120] or "WhatsApp Group",
                "body": "\n".join(body_parts),
                "post_url": url,
                "posted_at": datetime.now(timezone.utc).isoformat(),
                "metadata": {
                    "group_name": group_name,
                    "description": group_desc,
                    "icon_url": icon_url,
                    "member_count": member_count,
                    "invite_code": extract_entity_id(url, "whatsapp"),
                },
            })

        return {
            "success": True,
            "posts_found": len(posts),
            "posts": posts,
            "auth_required": False,
        }

    except requests.RequestException as e:
        return {"success": False, "error": str(e), "posts": [], "posts_found": 0}

SCRAPERS = {
    ("linkedin", "page"): scrape_linkedin_page,
    ("linkedin", "group"): scrape_linkedin_group,
    ("facebook", "page"): scrape_facebook_page,
    ("facebook", "group"): scrape_facebook_group,
    ("teams", "group"): scrape_teams_group,
    ("instagram", "page"): scrape_instagram_page,
    ("whatsapp", "group"): scrape_whatsapp_group,
}


def save_posts(conn: sqlite3.Connection, url_id: int, platform: str,
               entity_type: str, posts: list[dict]) -> int:
    """Save scraped posts to the collected_posts table. Returns count saved."""
    saved = 0
    now = datetime.now(timezone.utc).isoformat()
    for post in posts:
        pid = _post_id(
            post.get("title", ""),
            post.get("author", "unknown"),
            post.get("posted_at", now),
            platform,
        )
        try:
            conn.execute("""
                INSERT OR IGNORE INTO collected_posts
                    (id, url_id, platform, entity_type, author, title, body,
                     post_url, posted_at, collected_at, metadata)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                pid, url_id, platform, entity_type,
                post.get("author", ""),
                post.get("title", ""),
                post.get("body", ""),
                post.get("post_url", ""),
                post.get("posted_at", now),
                now,
                json.dumps(post.get("metadata", {}), ensure_ascii=True),
            ))
            if conn.execute("SELECT changes()").fetchone()[0] > 0:
                saved += 1
        except sqlite3.Error:
            continue
    return saved


# ═══════════════════════════════════════════════════════════════════════
# Provider Directory — Voice / SMS / WhatsApp platform rates & contacts
# ═══════════════════════════════════════════════════════════════════════

PROVIDER_LISTING_SITES = [
    # Known VoIP/SMS provider listing and comparison sites
    "https://www.voip-info.org/",
    "https://www.g2.com/categories/voip",
    "https://www.capterra.com/voip-software/",
    "https://www.trustpilot.com/categories/telecommunications",
    "https://www.getapp.com/it-communications-software/voip/",
]


def _init_provider_db(conn: sqlite3.Connection) -> None:
    """Ensure the provider_directory table exists."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS provider_directory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_name TEXT NOT NULL,
            platform_type TEXT NOT NULL DEFAULT 'voip',
            rate_info TEXT,
            telegram_id TEXT,
            whatsapp_id TEXT,
            email TEXT,
            web_address TEXT,
            country TEXT,
            description TEXT,
            source_url TEXT,
            collected_at TEXT NOT NULL,
            metadata TEXT DEFAULT '{}'
        );

        CREATE INDEX IF NOT EXISTS idx_provider_company ON provider_directory(company_name);
        CREATE INDEX IF NOT EXISTS idx_provider_type ON provider_directory(platform_type);
        CREATE INDEX IF NOT EXISTS idx_provider_country ON provider_directory(country);
    """)


def _scrape_provider_directory(session: requests.Session, url: str) -> list[dict]:
    """Scrape a VoIP/SMS provider listing page for company info.

    Looks for common patterns in provider listing sites:
    - Tables with company/rate columns
    - Cards/divs with company contact info
    - Schema.org Organization markup
    - Generic contact extraction (emails, phone patterns, Telegram/WhatsApp links)
    """
    results: list[dict] = []
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        resp.raise_for_status()
        html = resp.text
        soup = BeautifulSoup(html, "lxml")

        # --- Strategy 1: Schema.org Organization markup ---
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "")
                items = data if isinstance(data, list) else [data]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    if item.get("@type") in ("Organization", "LocalBusiness", "Corporation"):
                        provider: dict[str, Any] = {
                            "company_name": item.get("name", ""),
                            "email": item.get("email", "") or "",
                            "web_address": item.get("url", "") or item.get("sameAs", [""])[0] if isinstance(item.get("sameAs"), list) else "",
                            "description": item.get("description", ""),
                            "source_url": url,
                        }
                        # Extract telephone
                        telephone = item.get("telephone", "") or ""
                        if telephone:
                            provider["whatsapp_id"] = telephone  # could be WhatsApp Business number
                        # Extract address
                        address = item.get("address", {})
                        if isinstance(address, dict):
                            provider["country"] = address.get("addressCountry", "")
                        if provider["company_name"]:
                            results.append(provider)
            except (json.JSONDecodeError, TypeError):
                continue

        # --- Strategy 2: Table-based pricing/company lists ---
        for table in soup.find_all("table"):
            headers: list[str] = []
            thead = table.find("thead")
            if thead:
                headers = [th.get_text(strip=True).lower() for th in thead.find_all("th")]
            if not headers:
                first_row = table.find("tr")
                if first_row:
                    headers = [th.get_text(strip=True).lower() for th in first_row.find_all(["th", "td"])]

            # Check if this table looks like a provider listing
            company_col = next((i for i, h in enumerate(headers) if h in ("company", "provider", "name", "vendor", "service")), None)
            if company_col is None:
                continue

            rate_col = next((i for i, h in enumerate(headers) if h in ("price", "rate", "pricing", "cost", "starting at", "from")), None)

            for row in table.find_all("tr")[1:]:  # skip header
                cells = row.find_all(["td", "th"])
                if len(cells) <= company_col:
                    continue
                company = cells[company_col].get_text(strip=True)
                if not company or len(company) < 2:
                    continue

                provider: dict[str, Any] = {
                    "company_name": company,
                    "source_url": url,
                }
                if rate_col is not None and len(cells) > rate_col:
                    provider["rate_info"] = cells[rate_col].get_text(strip=True)

                # Try to find links in the company cell
                link = cells[company_col].find("a", href=True)
                if link:
                    href = link["href"]
                    provider["web_address"] = href if href.startswith("http") else ""

                results.append(provider)

        # --- Strategy 3: Card-based layouts ---
        if not results:
            card_selectors = [
                {"class_": re.compile(r"provider|vendor|company|listing", re.I)},
                {"class_": re.compile(r"card|tile|item", re.I)},
            ]
            for attrs in card_selectors:
                cards = soup.find_all("div", attrs)
                for card in cards:
                    text = card.get_text(separator=" ", strip=True)
                    if len(text) < 30:
                        continue

                    # Extract company name from heading
                    heading = card.find(["h1", "h2", "h3", "h4", "strong"])
                    company = heading.get_text(strip=True) if heading else ""
                    if not company or len(company) < 2:
                        # Use first line as company name
                        lines = text.split(".")[:1]
                        company = lines[0].strip()[:80] if lines else ""

                    # Extract emails
                    emails = re.findall(r'[\w.+-]+@[\w-]+\.[\w.-]+', text)
                    email = emails[0] if emails else ""

                    # Extract Telegram links
                    tg_match = re.search(r'(?:t\.me|telegram\.me)/([\w_]{5,})', text, re.I)
                    tg_id = tg_match.group(1) if tg_match else ""

                    # Extract WhatsApp
                    wa_match = re.search(r'(?:wa\.me|whatsapp\.com)/([\d+]{7,})', text, re.I)
                    wa_id = wa_match.group(1) if wa_match else ""

                    # Extract web address
                    links = card.find_all("a", href=True)
                    web_addrs = [l["href"] for l in links if l["href"].startswith("http") and "google" not in l["href"].lower() and "facebook" not in l["href"].lower()]
                    web_address = web_addrs[0] if web_addrs else ""

                    provider = {
                        "company_name": company[:200],
                        "email": email,
                        "telegram_id": tg_id,
                        "whatsapp_id": wa_id,
                        "web_address": web_address,
                        "description": text[:500],
                        "source_url": url,
                    }
                    results.append(provider)

        # --- Strategy 4: Generic contact extraction from full page ---
        if not results:
            page_text = soup.get_text(separator=" ", strip=True)[:50000]

            # Extract emails
            emails = list(set(re.findall(r'[\w.+-]+@[\w-]+\.[\w.-]+', page_text)))[:10]

            # Extract Telegram channels/groups
            tg_ids = list(set(re.findall(r'(?:t\.me|telegram\.me)/([\w_]{5,})', page_text, re.I)))[:10]

            # Extract WhatsApp numbers
            wa_ids = list(set(re.findall(r'(?:wa\.me|whatsapp\.com)/([\d+]{7,})', page_text, re.I)))[:10]

            # Extract web addresses (non-social)
            web_addrs = list(set(
                href for a in soup.find_all("a", href=True)
                if (href := a["href"]).startswith("http")
                and not any(s in href.lower() for s in ("google", "facebook", "twitter", "linkedin", "instagram", "youtube"))
            ))[:10]

            # Try to split into logical company groupings
            # If we found companies with contact info
            if emails or tg_ids or wa_ids:
                company_name = extract_entity_id(url, "provider") or "Provider"
                results.append({
                    "company_name": company_name,
                    "email": emails[0] if emails else "",
                    "telegram_id": tg_ids[0] if tg_ids else "",
                    "whatsapp_id": wa_ids[0] if wa_ids else "",
                    "web_address": web_addrs[0] if web_addrs else url,
                    "description": page_text[:500],
                    "source_url": url,
                })

        return results

    except requests.RequestException as e:
        print(f"    ⚠ Provider scrape error: {e}")
        return []


def _save_providers(conn: sqlite3.Connection, providers: list[dict]) -> int:
    """Save scraped provider entries. Returns count saved."""
    saved = 0
    now = datetime.now(timezone.utc).isoformat()
    for p in providers:
        company = (p.get("company_name") or "").strip()
        if not company:
            continue
        # Dedupe by company_name + web_address
        existing = conn.execute(
            "SELECT id FROM provider_directory WHERE company_name = ? AND (web_address = ? OR (web_address IS NULL AND ? IS NULL))",
            (company, p.get("web_address", ""), p.get("web_address", "")),
        ).fetchone()
        if existing:
            # Update existing entry
            conn.execute("""
                UPDATE provider_directory SET
                    platform_type = COALESCE(NULLIF(?, ''), platform_type),
                    rate_info = COALESCE(NULLIF(?, ''), rate_info),
                    telegram_id = COALESCE(NULLIF(?, ''), telegram_id),
                    whatsapp_id = COALESCE(NULLIF(?, ''), whatsapp_id),
                    email = COALESCE(NULLIF(?, ''), email),
                    web_address = COALESCE(NULLIF(?, ''), web_address),
                    country = COALESCE(NULLIF(?, ''), country),
                    description = COALESCE(NULLIF(?, ''), description),
                    collected_at = ?,
                    metadata = ?
                WHERE id = ?
            """, (
                p.get("platform_type", "voip"),
                p.get("rate_info", ""),
                p.get("telegram_id", ""),
                p.get("whatsapp_id", ""),
                p.get("email", ""),
                p.get("web_address", ""),
                p.get("country", ""),
                p.get("description", ""),
                now,
                json.dumps(p.get("metadata", {}), ensure_ascii=True),
                existing["id"],
            ))
            saved += 1
        else:
            try:
                conn.execute("""
                    INSERT INTO provider_directory
                        (company_name, platform_type, rate_info, telegram_id,
                         whatsapp_id, email, web_address, country,
                         description, source_url, collected_at, metadata)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    company,
                    p.get("platform_type", "voip"),
                    p.get("rate_info", ""),
                    p.get("telegram_id", ""),
                    p.get("whatsapp_id", ""),
                    p.get("email", ""),
                    p.get("web_address", ""),
                    p.get("country", ""),
                    p.get("description", ""),
                    p.get("source_url", ""),
                    now,
                    json.dumps(p.get("metadata", {}), ensure_ascii=True),
                ))
                saved += 1
            except sqlite3.Error:
                continue
    conn.commit()
    return saved


# ── CLI Commands ─────────────────────────────────────────────────────

def _add_single_url(conn: sqlite3.Connection, url: str, label: str = "", quiet: bool = False) -> bool:
    """Add a single URL to tracked_urls. Returns True if added, False if skipped."""
    try:
        info = classify_url(url)
    except ValueError as e:
        if not quiet:
            print(f"[SKIP] {url[:60]}: {e}")
        return False
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn.execute("""
            INSERT INTO tracked_urls (url, label, platform, entity_type, status, created_at)
            VALUES (?, ?, ?, ?, 'pending', ?)
        """, (url, label or extract_entity_id(url, info["platform"]),
              info["platform"], info["entity_type"], now))
        conn.commit()
        if not quiet:
            print(f"[OK] Added {info['platform']} {info['entity_type']}: {label or url[:60]}")
        return True
    except sqlite3.IntegrityError:
        if not quiet:
            print(f"[SKIP] Already tracked: {url[:60]}")
        return False


def cmd_add(url: str, label: str = ""):
    init_db()
    conn = get_db()
    _add_single_url(conn, url, label)
    conn.close()


def cmd_bulk_add(csv_path: str, collect: bool = False):
    """Bulk-add URLs from a CSV file.

    CSV format (header row optional):
        url,label
        https://linkedin.com/groups/123/,My LinkedIn Group
        https://facebook.com/SomePage,Facebook Page

    If no header row, the first column is treated as URL and second as label.
    Lines starting with # are treated as comments and skipped.
    """
    csv_file = Path(csv_path)
    if not csv_file.is_file():
        print(f"Error: file not found: {csv_path}")
        sys.exit(1)

    init_db()
    conn = get_db()

    added = 0
    skipped = 0
    errors = 0
    total = 0

    with open(csv_file, "r", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        for row_num, row in enumerate(reader, 1):
            # Skip empty rows and comments
            if not row or not any(cell.strip() for cell in row):
                continue
            if row[0].strip().startswith("#"):
                continue

            total += 1
            url = row[0].strip() if row else ""
            label = row[1].strip() if len(row) > 1 else ""

            if not url:
                print(f"[SKIP] Row {row_num}: empty URL")
                errors += 1
                continue

            # Skip header-like rows
            if url.lower() in ("url", "link", "address"):
                total -= 1
                continue

            if _add_single_url(conn, url, label):
                added += 1
            else:
                skipped += 1

    conn.close()

    print(f"\n{'='*50}")
    print(f"Bulk-add complete: {added} added, {skipped} skipped, {errors} errors (of {total} rows)")

    if collect and added > 0:
        print("\nRunning collection on newly added URLs...")
        cmd_collect(all_urls=False)


def cmd_list(json_output: bool = False):
    init_db()
    conn = get_db()
    rows = conn.execute("""
        SELECT id, url, label, platform, entity_type, status, post_count,
               last_collected_at, error_message, created_at
        FROM tracked_urls ORDER BY created_at DESC
    """).fetchall()
    conn.close()

    if not rows:
        if json_output:
            print(json.dumps({"tracked": [], "count": 0}))
        else:
            print("No URLs tracked yet. Use: python url_collector.py add <url>")
        return

    if json_output:
        result = []
        for r in rows:
            result.append({
                "id": r["id"],
                "url": r["url"],
                "label": r["label"],
                "platform": r["platform"],
                "entity_type": r["entity_type"],
                "status": r["status"],
                "post_count": r["post_count"],
                "last_collected_at": r["last_collected_at"],
                "error_message": r["error_message"],
                "created_at": r["created_at"],
            })
        print(json.dumps({"tracked": result, "count": len(result)}))
        return

    print(f"{'ID':<4} {'Platform':<10} {'Type':<8} {'Status':<10} {'Posts':<6} {'Label / URL'}")
    print("-" * 80)
    for r in rows:
        status_icon = {"completed": "✅", "pending": "⏳", "failed": "❌", "running": "🔄"}.get(r["status"], "❓")
        print(f"{r['id']:<4} {r['platform']:<10} {r['entity_type']:<8} "
              f"{status_icon} {r['status']:<7} {r['post_count']:<6} {r['label']}")
        if r["error_message"]:
            print(f"     ⚠ {r['error_message'][:100]}")


def cmd_collect(url_id: int | None = None, all_urls: bool = False):
    init_db()
    conn = get_db()

    if url_id:
        rows = conn.execute(
            "SELECT * FROM tracked_urls WHERE id = ?", (url_id,)
        ).fetchall()
    elif all_urls:
        rows = conn.execute(
            "SELECT * FROM tracked_urls ORDER BY created_at"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM tracked_urls WHERE status IN ('pending', 'failed') ORDER BY created_at"
        ).fetchall()

    if not rows:
        print("No URLs to collect. Add some first: python url_collector.py add <url>")
        conn.close()
        return

    total_posts = 0
    for row in rows:
        print(f"\n{'='*60}")
        print(f"[{row['id']}] {row['platform']} {row['entity_type']}: {row['label']}")
        print(f"    URL: {row['url']}")

        conn.execute("UPDATE tracked_urls SET status='running' WHERE id=?", (row["id"],))
        conn.commit()

        scraper = SCRAPERS.get((row["platform"], row["entity_type"]))
        if not scraper:
            msg = f"No scraper for {row['platform']} {row['entity_type']}"
            print(f"    ❌ {msg}")
            conn.execute("UPDATE tracked_urls SET status='failed', error_message=? WHERE id=?",
                         (msg, row["id"]))
            conn.commit()
            continue

        session = _build_session(row["platform"])
        result = scraper(session, row["url"])

        now = datetime.now(timezone.utc).isoformat()

        if not result["success"]:
            msg = result.get("error", "Unknown error")
            print(f"    ❌ {msg}")
            conn.execute("UPDATE tracked_urls SET status='failed', error_message=?, last_collected_at=? WHERE id=?",
                         (msg, now, row["id"]))
            conn.commit()
            continue

        posts = result["posts"]
        saved = save_posts(conn, row["id"], row["platform"], row["entity_type"], posts)

        if result.get("auth_required") and saved == 0:
            msg = "Authentication required — set LINKEDIN_COOKIE, FACEBOOK_COOKIE, INSTAGRAM_COOKIE, or TEAMS_COOKIE env var"
            print(f"    🔒 {msg}")
            conn.execute("UPDATE tracked_urls SET status='failed', error_message=?, last_collected_at=? WHERE id=?",
                         (msg, now, row["id"]))
        else:
            total_saved = (row["post_count"] or 0) + saved
            conn.execute("UPDATE tracked_urls SET status='completed', post_count=?, last_collected_at=?, error_message=NULL WHERE id=?",
                         (total_saved, now, row["id"]))
            print(f"    ✅ Found {len(posts)} posts, saved {saved} new (total: {total_saved})")

        conn.commit()
        total_posts += saved

        if len(rows) > 1:
            time.sleep(FETCH_DELAY)

    conn.close()
    print(f"\n{'='*60}")
    print(f"Done. {total_posts} new posts saved across {len(rows)} URLs.")


def cmd_paste(url_id: int, content: str, author: str = "Pasted"):
    """Parse pasted content into individual posts and store them."""
    init_db()
    conn = get_db()

    row = conn.execute(
        "SELECT id, platform, entity_type, url, label, post_count FROM tracked_urls WHERE id = ?",
        (url_id,)
    ).fetchone()

    if not row:
        print(f"Error: No tracked URL with id={url_id}")
        conn.close()
        return

    platform = row["platform"]
    entity_type = row["entity_type"]
    print(f"Pasting into [{url_id}] {row['label']} ({platform} {entity_type})")

    # Split content into individual posts by blank lines
    posts: list[dict] = []
    for block in content.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        lines = block.split("\n", 1)
        title = lines[0].strip()[:120]
        body = block
        if len(lines) > 1:
            body = "\n".join(lines[1:])
            title = lines[0].strip()[:120]
        posts.append({
            "author": author,
            "title": title,
            "body": body,
            "post_url": row["url"],
            "posted_at": datetime.now(timezone.utc).isoformat(),
        })

    saved = save_posts(conn, url_id, platform, entity_type, posts)
    total = (row["post_count"] or 0) + saved
    conn.execute(
        "UPDATE tracked_urls SET status='completed', post_count=?, last_collected_at=? WHERE id=?",
        (total, datetime.now(timezone.utc).isoformat(), url_id),
    )
    conn.commit()
    conn.close()

    print(f"[OK] Parsed {len(posts)} posts from pasted content, saved {saved} new (total: {total})")
    for i, post in enumerate(posts):
        print(f"  {i+1}. {post['title'][:80]}")


def _build_markdown(rows, title: str = "Collected Posts Report") -> str:
    """Build a formatted Markdown report from collected posts."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # Group posts by tracked URL
    by_url: dict[int, dict] = {}
    for r in rows:
        url_id = r["url_id"]
        if url_id not in by_url:
            by_url[url_id] = {
                "platform": r["platform"],
                "entity_type": r["entity_type"],
                "label": r["url_label"],
                "source_url": r["source_url"],
                "posts": [],
            }
        by_url[url_id]["posts"].append(dict(r))

    total_posts = len(rows)
    total_urls = len(by_url)
    platforms = sorted(set(r["platform"] for r in rows))

    lines: list[str] = []
    lines.append(f"# {title}")
    lines.append("")
    lines.append(f"**Generated:** {now}  ")
    lines.append(f"**Total posts:** {total_posts} · **Tracked URLs:** {total_urls} · "
                 f"**Platforms:** {', '.join(p.capitalize() for p in platforms)}")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("## 📊 Summary")
    lines.append("")

    for url_id, group in sorted(by_url.items(), key=lambda x: x[0]):
        post_count = len(group["posts"])
        lines.append(f"- **{group['label']}** ({group['platform']} {group['entity_type']}) — "
                     f"{post_count} post{'s' if post_count != 1 else ''}")
        lines.append(f"  `{group['source_url']}`")

    lines.append("")
    lines.append("---")
    lines.append("")

    # Detailed posts by URL
    for url_id, group in sorted(by_url.items(), key=lambda x: x[0]):
        emoji = "👥" if group["entity_type"] == "group" else "📄"
        lines.append(f"## {emoji} {group['label']}")
        lines.append("")
        lines.append(f"**Platform:** {group['platform'].capitalize()} · "
                     f"**Type:** {group['entity_type']} · "
                     f"**Posts:** {len(group['posts'])}")
        lines.append("")
        lines.append(f"**URL:** {group['source_url']}")
        lines.append("")

        for i, post in enumerate(group["posts"], 1):
            posted = post.get("posted_at", "")[:19] if post.get("posted_at") else "unknown"
            author = post.get("author", "Unknown")
            title_text = post.get("title", "") or "(no title)"
            body = post.get("body", "") or ""
            post_url = post.get("post_url", "") or group["source_url"]

            lines.append(f"### {i}. {title_text}")
            lines.append("")
            lines.append(f"**Author:** {author}  ")
            lines.append(f"**Posted:** {posted}  ")
            if post_url:
                lines.append(f"**Link:** {post_url}  ")
            lines.append("")
            if body and body != title_text:
                # Write body paragraphs with blank-line separation
                prev_empty = False
                for para in body.split("\n"):
                    para = para.strip()
                    if para:
                        lines.append(para)
                        prev_empty = False
                    elif not prev_empty:
                        lines.append("")
                        prev_empty = True
                lines.append("")
            lines.append("---")
            lines.append("")

    lines.append(f"*Report generated by Audify on {now}*")
    lines.append("")
    return "\n".join(lines)


def _build_pdf(rows, title: str = "Collected Posts Report", output_path: Path | None = None) -> Path:
    """Build a formatted PDF report from collected posts."""
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    # ── Title page ──
    pdf.set_font("Helvetica", "B", 22)
    pdf.cell(0, 14, title, new_x="LMARGIN", new_y="NEXT", align="C")
    pdf.ln(4)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(100, 100, 100)
    pdf.cell(0, 6, f"Generated: {now}", new_x="LMARGIN", new_y="NEXT", align="C")
    pdf.ln(6)

    # ── Summary table ──
    by_url: dict[int, dict] = {}
    for r in rows:
        url_id = r["url_id"]
        if url_id not in by_url:
            by_url[url_id] = {
                "label": r["url_label"],
                "platform": r["platform"],
                "entity_type": r["entity_type"],
                "source_url": r["source_url"],
                "posts": [],
            }
        by_url[url_id]["posts"].append(dict(r))

    pdf.set_font("Helvetica", "B", 13)
    pdf.set_text_color(0, 0, 0)
    pdf.cell(0, 10, "Summary", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    pdf.set_fill_color(240, 240, 245)
    pdf.cell(80, 7, "  Source", border=1, fill=True)
    pdf.cell(18, 7, "Posts", border=1, fill=True, align="C")
    pdf.cell(0, 7, "  URL", border=1, fill=True, new_x="LMARGIN", new_y="NEXT")
    for url_id, group in sorted(by_url.items(), key=lambda x: x[0]):
        label = group["label"][:35]
        count = str(len(group["posts"]))
        src_url = group["source_url"][:62]
        pdf.cell(80, 6, f"  {label}", border=1)
        pdf.cell(18, 6, count, border=1, align="C")
        pdf.cell(0, 6, f"  {src_url}", border=1, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(6)

    # ── Posts ──
    for url_id, group in sorted(by_url.items(), key=lambda x: x[0]):
        pdf.add_page()
        pdf.set_font("Helvetica", "B", 14)
        icon = "[GROUP]" if group["entity_type"] == "group" else "[PAGE]"
        pdf.cell(0, 10, f"{icon} {group['label']}", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 9)
        pdf.set_text_color(80, 80, 80)
        pdf.cell(0, 5, f"{group['platform'].capitalize()}  |  {group['entity_type']}  |  {len(group['posts'])} posts", new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(60, 60, 140)
        pdf.set_font("Helvetica", "", 8)
        pdf.cell(0, 5, group["source_url"], new_x="LMARGIN", new_y="NEXT", link=group["source_url"])
        pdf.ln(6)

        for i, post in enumerate(group["posts"], 1):
            # Check if we need a page break
            if pdf.get_y() > 245:
                pdf.add_page()

            pdf.set_text_color(0, 0, 0)
            pdf.set_font("Helvetica", "B", 11)
            title_text = (post.get("title") or "(no title)")[:100]
            pdf.cell(0, 7, f"{i}. {title_text}", new_x="LMARGIN", new_y="NEXT")

            pdf.set_font("Helvetica", "", 9)
            pdf.set_text_color(100, 100, 100)
            author = post.get("author") or "Unknown"
            posted = (post.get("posted_at") or "")[:19]
            pdf.cell(0, 5, f"Author: {author}    Posted: {posted}", new_x="LMARGIN", new_y="NEXT")

            body = (post.get("body") or "").strip()
            if body and body != (post.get("title") or ""):
                pdf.set_text_color(40, 40, 40)
                pdf.set_font("Helvetica", "", 9)
                pdf.ln(2)
                # Write body with word wrapping
                for para in body.split("\n"):
                    para = para.strip()
                    if para:
                        pdf.multi_cell(0, 5, para, new_x="LMARGIN", new_y="NEXT")
                pdf.ln(1)

            # Separator line
            pdf.set_draw_color(220, 220, 230)
            pdf.line(10, pdf.get_y() + 2, 200, pdf.get_y() + 2)
            pdf.ln(5)

    # ── Footer on last page ──
    pdf.set_font("Helvetica", "I", 8)
    pdf.set_text_color(150, 150, 150)
    pdf.cell(0, 5, f"Generated by Audify  |  {now}", align="C")

    path = output_path or (REPORTS_DIR / "collected_posts.pdf")
    pdf.output(str(path))
    return path


def cmd_export(fmt: str = "csv"):
    init_db()
    conn = get_db()

    rows = conn.execute("""
        SELECT p.*, u.label as url_label, u.url as source_url
        FROM collected_posts p
        JOIN tracked_urls u ON p.url_id = u.id
        ORDER BY p.posted_at DESC, p.collected_at DESC
    """).fetchall()
    conn.close()

    if not rows:
        print("No posts collected yet. Run: python url_collector.py collect")
        return

    if fmt == "json":
        output = []
        for r in rows:
            d = dict(r)
            d["metadata"] = json.loads(d.get("metadata", "{}"))
            output.append(d)
        path = REPORTS_DIR / "collected_posts.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(output, f, indent=2, ensure_ascii=False, default=str)
        print(f"[CSV→JSON] {path} ({len(rows)} posts)")

    elif fmt == "pdf":
        path = _build_pdf(rows, output_path=REPORTS_DIR / "collected_posts.pdf")
        print(f"[PDF] {path} ({len(rows)} posts)")

        # Per-platform PDF
        for platform in ["linkedin", "facebook", "teams", "instagram", "whatsapp"]:
            platform_rows = [r for r in rows if r["platform"] == platform]
            if not platform_rows:
                continue
            path = _build_pdf(
                platform_rows,
                title=f"{platform.capitalize()} Collected Posts Report",
                output_path=REPORTS_DIR / f"collected_{platform}.pdf",
            )
            print(f"[PDF] {path} ({len(platform_rows)} posts)")

    elif fmt == "md":
        path = REPORTS_DIR / "collected_posts.md"
        md_content = _build_markdown(rows)
        path.write_text(md_content, encoding="utf-8")
        print(f"[MD] {path} ({len(rows)} posts)")

        # Per-platform markdown
        for platform in ["linkedin", "facebook", "teams", "instagram", "whatsapp"]:
            platform_rows = [r for r in rows if r["platform"] == platform]
            if not platform_rows:
                continue
            path = REPORTS_DIR / f"collected_{platform}.md"
            md_content = _build_markdown(
                platform_rows,
                title=f"{platform.capitalize()} Collected Posts Report",
            )
            path.write_text(md_content, encoding="utf-8")
            print(f"[MD] {path} ({len(platform_rows)} posts)")

    else:
        path = REPORTS_DIR / "collected_posts.csv"
        columns = ["id", "platform", "entity_type", "url_label", "source_url",
                   "author", "title", "body", "post_url", "posted_at", "collected_at"]
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            for r in rows:
                writer.writerow({k: (dict(r).get(k, "") or "") for k in columns})
        print(f"[CSV] {path} ({len(rows)} posts)")

        # Also export per-platform
        for platform in ["linkedin", "facebook", "teams", "instagram", "whatsapp"]:
            platform_rows = [r for r in rows if r["platform"] == platform]
            if not platform_rows:
                continue
            path = REPORTS_DIR / f"collected_{platform}.csv"
            columns = ["id", "platform", "entity_type", "url_label", "source_url",
                       "author", "title", "body", "post_url", "posted_at", "collected_at"]
            with open(path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
                writer.writeheader()
                for r in platform_rows:
                    writer.writerow({k: (dict(r).get(k, "") or "") for k in columns})
            print(f"[CSV] {path} ({len(platform_rows)} posts)")


# ── Leads Export ──────────────────────────────────────────────────────

GENERIC_AUTHORS: set[str] = {
    "Unknown", "LinkedIn Member", "Page Owner", "Group Member",
    "Team Member", "Page", "Instagram User", "WhatsApp Group", "Pasted",
}


def _extract_contacts(text: str) -> dict[str, str]:
    """Extract email, phone, Telegram, and WhatsApp contacts from text."""
    contacts: dict[str, str] = {}
    # Email
    emails = re.findall(r'[\w.+-]+@[\w-]+\.[\w.-]+', text)
    if emails:
        contacts["email"] = ", ".join(set(emails[:3]))
    # Phone numbers (international format)
    phones = re.findall(r'\+?[\d]{7,15}', text)
    if phones:
        contacts["phone"] = ", ".join(set(phones[:3]))
    # Telegram
    tg_matches = re.findall(r'(?:t\.me|telegram\.me)/([\w_]{5,})', text, re.I)
    if tg_matches:
        contacts["telegram"] = ", ".join(set(tg_matches[:3]))
    # WhatsApp
    wa_matches = re.findall(r'(?:wa\.me|whatsapp\.com)/([\d+]{7,})', text, re.I)
    if wa_matches:
        contacts["whatsapp"] = ", ".join(set(wa_matches[:3]))
    # Web URLs (non-social)
    urls = re.findall(
        r'https?://[^\s<>"{}|\\^`\[\]]+',
        text,
    )
    non_social = [
        u for u in urls
        if not any(s in u.lower() for s in ("facebook", "linkedin", "instagram", "twitter", "youtube", "t.me", "wa.me"))
    ]
    if non_social:
        contacts["website"] = ", ".join(set(non_social[:3]))
    return contacts


def cmd_leads_export(fmt: str = "csv", limit: int = 100, offset: int = 0):
    """Export a deduplicated leads CSV of authors, profile URLs, and contact info.

    Queries collected posts, groups them by (author, platform),
    deduplicates, and produces one row per unique author with:
    - Author name, platform, source URL (the page/group they posted on)
    - Profile URL (from metadata)
    - Headline / bio (from metadata)
    - Post count
    - Extracted contacts (email, phone, Telegram, WhatsApp, website)

    Pagination: use --limit and --offset to page through results.
    Body texts are only fetched for the current page, so memory
    stays O(limit) regardless of total dataset size.
    """
    if limit < 1 or limit > 10000:
        limit = 100
    if offset < 0:
        offset = 0

    init_db()
    conn = get_db()

    generic_placeholders = ", ".join("?" for _ in GENERIC_AUTHORS)
    base_params: list[Any] = list(GENERIC_AUTHORS)

    # Count total leads (for pagination awareness)
    total_row = conn.execute(
        """
        SELECT COUNT(*) as total FROM (
            SELECT 1
            FROM collected_posts p
            JOIN tracked_urls u ON p.url_id = u.id
            WHERE p.author IS NOT NULL AND p.author != ''
              AND p.author NOT IN (""" + generic_placeholders + """)
            GROUP BY p.author, p.platform
        )
    """,
        base_params,
    ).fetchone()
    total_count = total_row["total"] if total_row else 0

    if total_count == 0:
        print("No leads to export. Collect some posts first: python url_collector.py collect")
        conn.close()
        return

    # Fetch only the current page of leads
    page_rows = conn.execute(
        """
        SELECT p.author, p.platform, p.entity_type, p.metadata, p.body, p.post_url,
               u.label as source_label, u.url as source_url, u.id as url_id,
               COUNT(*) as post_count, MAX(p.collected_at) as last_seen
        FROM collected_posts p
        JOIN tracked_urls u ON p.url_id = u.id
        WHERE p.author IS NOT NULL AND p.author != ''
          AND p.author NOT IN (""" + generic_placeholders + """)
        GROUP BY p.author, p.platform
        ORDER BY last_seen DESC, post_count DESC
        LIMIT ? OFFSET ?
    """,
        base_params + [limit, offset],
    ).fetchall()

    if not page_rows:
        conn.close()
        print(f"No leads on page (offset {offset}). Total leads: {total_count}")
        return

    # Fetch body texts ONLY for the authors on this page (not the entire DB)
    page_authors: set[tuple[str, str]] = {(r["author"], r["platform"]) for r in page_rows}
    if page_authors:
        author_placeholders = ", ".join("(?, ?)" for _ in page_authors)
        flat_params: list[Any] = []
        for a, p in page_authors:
            flat_params.extend([a, p])
        all_posts = conn.execute(
            "SELECT author, platform, body FROM collected_posts "
            "WHERE body IS NOT NULL AND (author, platform) IN ("
            + author_placeholders + ")",
            flat_params,
        ).fetchall()
    else:
        all_posts = []

    body_map: dict[tuple[str, str], list[str]] = {}
    for p in all_posts:
        key = (p["author"], p["platform"])
        if key not in body_map:
            body_map[key] = []
        body_map[key].append(p["body"] or "")

    conn.close()

    # Build lead records
    leads: list[dict[str, Any]] = []
    for r in page_rows:
        metadata = {}
        try:
            metadata = json.loads(r["metadata"] or "{}")
        except (json.JSONDecodeError, TypeError):
            pass

        all_text = " ".join(body_map.get((r["author"], r["platform"]), []))
        contacts = _extract_contacts(all_text)

        lead: dict[str, Any] = {
            "author": r["author"],
            "platform": r["platform"],
            "entity_type": r["entity_type"],
            "profile_url": metadata.get("author_profile", ""),
            "headline": metadata.get("author_headline", "") or metadata.get("group_name", ""),
            "source_label": r["source_label"],
            "source_url": r["source_url"],
            "post_count": r["post_count"],
            "last_seen": r["last_seen"],
            "email": contacts.get("email", ""),
            "phone": contacts.get("phone", ""),
            "telegram": contacts.get("telegram", ""),
            "whatsapp": contacts.get("whatsapp", ""),
            "website": contacts.get("website", ""),
        }
        leads.append(lead)

    if fmt == "json":
        path = REPORTS_DIR / "leads.json"
        output: dict[str, Any] = {
            "leads": leads,
            "page": {"limit": limit, "offset": offset, "count": len(leads)},
            "total": total_count,
            "has_more": (offset + len(leads)) < total_count,
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(output, f, indent=2, ensure_ascii=False, default=str)
        print(f"[JSON] {path} ({len(leads)} leads, total: {total_count}, "
              f"page: {offset // limit + 1 if limit else 1})")

    elif fmt == "md":
        path = REPORTS_DIR / "leads.md"
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        lines: list[str] = []
        lines.append("# Leads Export")
        lines.append("")
        lines.append(f"**Generated:** {now}  ")
        lines.append(f"**Total leads:** {total_count}  ")
        lines.append(f"**Page:** {offset // limit + 1 if limit else 1} ({len(leads)} shown, offset {offset})")
        lines.append("")
        lines.append("---")
        lines.append("")
        for i, lead in enumerate(leads, 1):
            lines.append(f"## {i}. {lead['author']}")
            lines.append("")
            lines.append(f"- **Platform:** {lead['platform']} ({lead['entity_type']})")
            lines.append(f"- **Source:** [{lead['source_label']}]({lead['source_url']})")
            if lead["profile_url"]:
                lines.append(f"- **Profile:** [{lead['profile_url']}]({lead['profile_url']})")
            if lead["headline"]:
                lines.append(f"- **Headline:** {lead['headline']}")
            lines.append(f"- **Posts:** {lead['post_count']}")
            lines.append(f"- **Last seen:** {lead['last_seen'][:19] if lead['last_seen'] else '—'}")
            if lead["email"]:
                lines.append(f"- **Email:** {lead['email']}")
            if lead["phone"]:
                lines.append(f"- **Phone:** {lead['phone']}")
            if lead["telegram"]:
                lines.append(f"- **Telegram:** [@{lead['telegram']}](https://t.me/{lead['telegram']})")
            if lead["whatsapp"]:
                lines.append(f"- **WhatsApp:** [{lead['whatsapp']}](https://wa.me/{lead['whatsapp']})")
            if lead["website"]:
                lines.append(f"- **Website:** [{lead['website']}]({lead['website']})")
            lines.append("")
        lines.append(f"*Report generated by Audify on {now}*")
        lines.append("")
        path.write_text("\n".join(lines), encoding="utf-8")
        print(f"[MD] {path} ({len(leads)} leads)")

    else:
        path = REPORTS_DIR / "leads.csv"
        columns = ["author", "platform", "entity_type", "profile_url", "headline",
                   "source_label", "source_url", "post_count", "last_seen",
                   "email", "phone", "telegram", "whatsapp", "website"]
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            for lead in leads:
                writer.writerow(lead)
        print(f"[CSV] {path} ({len(leads)} leads, total: {total_count}, "
              f"page: {offset // limit + 1 if limit else 1})")


# ── Provider Directory CLI Commands ──────────────────────────────────

def cmd_provider_add(url: str, label: str = ""):
    """Add a provider listing URL for tracking.

    This stores the URL in a simple config (provider_urls.txt) so the
    collector knows which sites to crawl for provider info.
    """
    init_db()
    conn = get_db()
    _init_provider_db(conn)
    conn.close()

    providers_file = DATA_DIR / "provider_urls.txt"
    entry = f"{url}\t{label}\n" if label else f"{url}\n"
    existing_urls: set[str] = set()
    if providers_file.exists():
        existing_urls = {line.split("\t")[0].strip() for line in providers_file.read_text().splitlines() if line.strip()}
    if url in existing_urls:
        print(f"[SKIP] Provider URL already tracked: {url}")
        return
    with open(providers_file, "a") as f:
        f.write(entry)
    print(f"[OK] Added provider URL: {label or url}")
    print(f"     URL: {url}")


def cmd_provider_list(json_output: bool = False):
    """List all providers saved in the directory."""
    init_db()
    conn = get_db()
    _init_provider_db(conn)
    rows = conn.execute("""
        SELECT id, company_name, platform_type, rate_info, telegram_id,
               whatsapp_id, email, web_address, country, description,
               source_url, collected_at
        FROM provider_directory ORDER BY company_name ASC
    """).fetchall()
    conn.close()

    if not rows:
        if json_output:
            print(json.dumps({"providers": [], "count": 0}))
        else:
            print("No providers collected yet.")
            print("Add provider URLs: python url_collector.py provider add <url>")
            print("Or use manual entry: python url_collector.py provider manual")
        return

    if json_output:
        result = [dict(r) for r in rows]
        print(json.dumps({"providers": result, "count": len(result)}, default=str))
        return

    print(f"{'ID':<4} {'Company':<25} {'Type':<8} {'Rate':<15} {'Email':<25} {'TG/WA'}")
    print("-" * 100)
    for r in rows:
        company = (r["company_name"] or "")[:24]
        ptype = (r["platform_type"] or "voip")[:7]
        rate = (r["rate_info"] or "")[:14]
        email = (r["email"] or "")[:24]
        tg = f"TG:{r['telegram_id']}" if r["telegram_id"] else ""
        wa = f"WA:{r['whatsapp_id']}" if r["whatsapp_id"] else ""
        contact = f"{tg} {wa}".strip()[:20]
        print(f"{r['id']:<4} {company:<25} {ptype:<8} {rate:<15} {email:<25} {contact}")
        if r["web_address"]:
            print(f"     🌐 {r['web_address'][:80]}")


def cmd_provider_collect():
    """Collect provider data from tracked URLs and built-in listing sites."""
    init_db()
    conn = get_db()
    _init_provider_db(conn)
    conn.close()

    # Build a neutral session (no platform-specific cookies)
    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "DNT": "1",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
    })

    # Collect from user-added provider URLs
    providers_file = DATA_DIR / "provider_urls.txt"
    urls: list[str] = []
    if providers_file.exists():
        urls = [line.split("\t")[0].strip() for line in providers_file.read_text().splitlines() if line.strip()]

    # Also try built-in listing sites
    all_urls = urls + [s for s in PROVIDER_LISTING_SITES if s not in urls]

    if not all_urls:
        print("No provider URLs to collect — falling back to built-in listing sites.")
        all_urls = list(PROVIDER_LISTING_SITES)

    total_saved = 0
    conn = get_db()
    for url in all_urls:
        print(f"\n{'='*60}")
        print(f"Scanning: {url[:80]}")
        providers = _scrape_provider_directory(session, url)
        if providers:
            saved = _save_providers(conn, providers)
            total_saved += saved
            print(f"    ✅ Found {len(providers)} providers, saved {saved} entries")
            for p in providers[:5]:
                print(f"       • {p.get('company_name', '?')[:60]}")
            if len(providers) > 5:
                print(f"       … and {len(providers) - 5} more")
        else:
            print(f"    ⚠ No providers extracted")
        time.sleep(FETCH_DELAY)
    conn.close()

    print(f"\n{'='*60}")
    print(f"Done. {total_saved} provider entries saved/updated.")


def cmd_provider_manual():
    """Interactive manual entry of provider information."""
    init_db()
    print("\n=== Manual Provider Entry ===")
    print("Enter provider details. Leave blank and press Enter to finish.\n")

    entries: list[dict] = []
    while True:
        company = input("Company name: ").strip()
        if not company:
            break

        entry: dict[str, Any] = {"company_name": company}

        ptype = input("  Platform type [voip/sms/whatsapp/cloud]: ").strip()
        if ptype:
            entry["platform_type"] = ptype

        rate = input("  Rate info (e.g. '$0.005/SMS'): ").strip()
        if rate:
            entry["rate_info"] = rate

        tg = input("  Telegram ID (@username or t.me/...): ").strip()
        if tg:
            tg = tg.replace("https://t.me/", "").replace("t.me/", "").replace("@", "")
            entry["telegram_id"] = tg

        wa = input("  WhatsApp ID (+1234567890 or wa.me/...): ").strip()
        if wa:
            wa = wa.replace("https://wa.me/", "").replace("wa.me/", "")
            entry["whatsapp_id"] = wa

        email = input("  Email: ").strip()
        if email:
            entry["email"] = email

        web = input("  Web address: ").strip()
        if web:
            entry["web_address"] = web

        country = input("  Country: ").strip()
        if country:
            entry["country"] = country

        desc = input("  Description: ").strip()
        if desc:
            entry["description"] = desc

        entries.append(entry)
        print(f"  ✅ Added: {company}\n")

    if not entries:
        print("No entries added.")
        return

    conn = get_db()
    _init_provider_db(conn)
    saved = _save_providers(conn, entries)
    conn.close()
    print(f"\n[OK] Saved {saved} provider entries.")


def _build_provider_markdown(rows) -> str:
    """Build a Markdown report from provider directory entries."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    lines: list[str] = []
    lines.append("# VoIP / SMS Provider Directory")
    lines.append("")
    lines.append(f"**Generated:** {now}  ")
    lines.append(f"**Total providers:** {len(rows)}")
    lines.append("")
    lines.append("---")
    lines.append("")

    for i, r in enumerate(rows, 1):
        company = r.get("company_name", "Unknown")
        ptype = r.get("platform_type", "voip")
        lines.append(f"## {i}. {company}")
        lines.append("")
        lines.append(f"- **Type:** {ptype}")
        if r.get("rate_info"):
            lines.append(f"- **Rate:** {r['rate_info']}")
        if r.get("email"):
            lines.append(f"- **Email:** {r['email']}")
        if r.get("telegram_id"):
            lines.append(f"- **Telegram:** [@{r['telegram_id']}](https://t.me/{r['telegram_id']})")
        if r.get("whatsapp_id"):
            lines.append(f"- **WhatsApp:** [{r['whatsapp_id']}](https://wa.me/{r['whatsapp_id']})")
        if r.get("web_address"):
            lines.append(f"- **Web:** [{r['web_address']}]({r['web_address']})")
        if r.get("country"):
            lines.append(f"- **Country:** {r['country']}")
        if r.get("description"):
            lines.append(f"- **Description:** {r['description'][:300]}")
        lines.append("")

    lines.append(f"*Directory generated by Audify on {now}*")
    lines.append("")
    return "\n".join(lines)


def cmd_provider_export(fmt: str = "csv"):
    """Export the provider directory."""
    init_db()
    conn = get_db()
    _init_provider_db(conn)
    rows = conn.execute("""
        SELECT * FROM provider_directory ORDER BY company_name ASC
    """).fetchall()
    conn.close()

    if not rows:
        print("No providers to export. Run: python url_collector.py provider collect")
        return

    if fmt == "json":
        output = [dict(r) for r in rows]
        for d in output:
            d["metadata"] = json.loads(d.get("metadata", "{}"))
        path = REPORTS_DIR / "provider_directory.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(output, f, indent=2, ensure_ascii=False, default=str)
        print(f"[JSON] {path} ({len(rows)} providers)")

    elif fmt == "md":
        path = REPORTS_DIR / "provider_directory.md"
        md_content = _build_provider_markdown([dict(r) for r in rows])
        path.write_text(md_content, encoding="utf-8")
        print(f"[MD] {path} ({len(rows)} providers)")

    elif fmt == "pdf":
        pdf = FPDF()
        pdf.set_auto_page_break(auto=True, margin=15)
        pdf.add_page()
        pdf.set_font("Helvetica", "B", 18)
        pdf.cell(0, 12, "VoIP / SMS Provider Directory", new_x="LMARGIN", new_y="NEXT", align="C")
        pdf.ln(4)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        pdf.set_font("Helvetica", "", 9)
        pdf.set_text_color(100, 100, 100)
        pdf.cell(0, 5, f"Generated: {now}  |  {len(rows)} providers", new_x="LMARGIN", new_y="NEXT", align="C")
        pdf.ln(6)

        for r in rows:
            if pdf.get_y() > 250:
                pdf.add_page()
            pdf.set_text_color(0, 0, 0)
            pdf.set_font("Helvetica", "B", 12)
            pdf.cell(0, 7, (r["company_name"] or "Unknown")[:80], new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("Helvetica", "", 9)
            pdf.set_text_color(80, 80, 80)
            details = []
            if r["platform_type"]:
                details.append(f"Type: {r['platform_type']}")
            if r["rate_info"]:
                details.append(f"Rate: {r['rate_info']}")
            if r["email"]:
                details.append(f"Email: {r['email']}")
            if r["telegram_id"]:
                details.append(f"TG: @{r['telegram_id']}")
            if r["whatsapp_id"]:
                details.append(f"WA: {r['whatsapp_id']}")
            if r["web_address"]:
                details.append(f"Web: {r['web_address']}")
            pdf.cell(0, 5, "  |  ".join(details), new_x="LMARGIN", new_y="NEXT")
            pdf.set_draw_color(220, 220, 230)
            pdf.line(10, pdf.get_y() + 2, 200, pdf.get_y() + 2)
            pdf.ln(4)

        pdf.set_font("Helvetica", "I", 8)
        pdf.set_text_color(150, 150, 150)
        pdf.cell(0, 5, f"Generated by Audify  |  {now}", align="C")
        path = REPORTS_DIR / "provider_directory.pdf"
        pdf.output(str(path))
        print(f"[PDF] {path} ({len(rows)} providers)")

    else:
        path = REPORTS_DIR / "provider_directory.csv"
        columns = ["id", "company_name", "platform_type", "rate_info", "telegram_id",
                   "whatsapp_id", "email", "web_address", "country", "description",
                   "source_url", "collected_at"]
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            for r in rows:
                writer.writerow({k: (dict(r).get(k, "") or "") for k in columns})
        print(f"[CSV] {path} ({len(rows)} providers)")


# ── CLI entry point ──────────────────────────────────────────────────

def main():
    if len(sys.argv) < 2:
        print(textwrap.dedent(__doc__))
        sys.exit(1)

    command = sys.argv[1]

    if command == "add":
        if len(sys.argv) < 3:
            print("Usage: python url_collector.py add <url> [--label \"Name\"]")
            sys.exit(1)
        url = sys.argv[2]
        label = ""
        for i, arg in enumerate(sys.argv):
            if arg == "--label" and i + 1 < len(sys.argv):
                label = sys.argv[i + 1]
        cmd_add(url, label)

    elif command == "list":
        json_out = "--json" in sys.argv
        cmd_list(json_output=json_out)

    elif command == "collect":
        url_id = None
        all_urls = "--all" in sys.argv
        if len(sys.argv) >= 3 and not sys.argv[2].startswith("--"):
            try:
                url_id = int(sys.argv[2])
            except ValueError:
                print(f"Invalid url_id: {sys.argv[2]}")
                sys.exit(1)
        cmd_collect(url_id, all_urls=all_urls)

    elif command == "paste":
        if len(sys.argv) < 3:
            print("Usage: python url_collector.py paste <url_id> [--author Name]")
            print("Paste content via stdin, e.g.: cat posts.txt | python url_collector.py paste 1")
            sys.exit(1)
        url_id = int(sys.argv[2])
        author = "Pasted"
        for i, arg in enumerate(sys.argv):
            if arg == "--author" and i + 1 < len(sys.argv):
                author = sys.argv[i + 1]
        content = sys.stdin.read()
        if not content.strip():
            print("Error: No content provided via stdin")
            sys.exit(1)
        cmd_paste(url_id, content, author)

    elif command == "bulk-add":
        if len(sys.argv) < 3:
            print("Usage: python url_collector.py bulk-add <csv_file> [--collect]")
            print("CSV columns: url,label (header row optional)")
            sys.exit(1)
        csv_path = sys.argv[2]
        do_collect = "--collect" in sys.argv
        cmd_bulk_add(csv_path, collect=do_collect)

    elif command == "export":
        fmt = "csv"
        for i, arg in enumerate(sys.argv):
            if arg == "--format" and i + 1 < len(sys.argv):
                fmt = sys.argv[i + 1]
        cmd_export(fmt)

    elif command == "leads-export":
        fmt = "csv"
        limit = 100
        offset = 0
        for i, arg in enumerate(sys.argv):
            if arg == "--format" and i + 1 < len(sys.argv):
                fmt = sys.argv[i + 1]
            elif arg == "--limit" and i + 1 < len(sys.argv):
                try:
                    limit = int(sys.argv[i + 1])
                except ValueError:
                    pass
            elif arg == "--offset" and i + 1 < len(sys.argv):
                try:
                    offset = int(sys.argv[i + 1])
                except ValueError:
                    pass
        cmd_leads_export(fmt, limit=limit, offset=offset)

    elif command == "cookies":
        if len(sys.argv) < 3:
            print("Usage: python url_collector.py cookies <list|set|clear>")
            sys.exit(1)
        sub = sys.argv[2]
        if sub == "list":
            json_out = "--json" in sys.argv
            cmd_cookies_list(json_output=json_out)
        elif sub == "set":
            if len(sys.argv) < 4:
                print("Usage: python url_collector.py cookies set <platform> [<value>]")
                sys.exit(1)
            value = sys.argv[4] if len(sys.argv) > 4 else ""
            cmd_cookies_set(sys.argv[3], value)
        elif sub == "clear":
            platform = sys.argv[3] if len(sys.argv) > 3 else None
            cmd_cookies_clear(platform)
        else:
            print(f"Unknown cookies command: {sub}")
            print("Available: list, set, clear")
            sys.exit(1)

    elif command == "provider":
        if len(sys.argv) < 3:
            print("Usage: python url_collector.py provider <add|list|collect|manual|export>")
            sys.exit(1)
        sub = sys.argv[2]

        if sub == "add":
            if len(sys.argv) < 4:
                print("Usage: python url_collector.py provider add <url> [--label \"Name\"]")
                sys.exit(1)
            url = sys.argv[3]
            label = ""
            for i, arg in enumerate(sys.argv):
                if arg == "--label" and i + 1 < len(sys.argv):
                    label = sys.argv[i + 1]
            cmd_provider_add(url, label)

        elif sub == "list":
            json_out = "--json" in sys.argv
            cmd_provider_list(json_output=json_out)

        elif sub == "collect":
            cmd_provider_collect()

        elif sub == "manual":
            cmd_provider_manual()

        elif sub == "export":
            fmt = "csv"
            for i, arg in enumerate(sys.argv):
                if arg == "--format" and i + 1 < len(sys.argv):
                    fmt = sys.argv[i + 1]
            cmd_provider_export(fmt)

        else:
            print(f"Unknown provider command: {sub}")
            print("Available: add, list, collect, manual, export")
            sys.exit(1)

    else:
        print(f"Unknown command: {command}")
        print("Available: add, list, bulk-add, collect, export, leads-export, provider")
        sys.exit(1)


if __name__ == "__main__":
    main()
