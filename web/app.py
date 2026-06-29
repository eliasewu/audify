"""FastAPI dashboard for Audify.

Reads the SQLite databases produced by the per-platform CLI tools
(facebook-activity-logger, x-activity-logger, linkedin-activity-logger)
through the shared `profile_activity_core.Database` class and exposes
both a JSON API and a small HTML dashboard on port 7171.

This module is intentionally read-only: ingestion should be performed
via the official CLI tools (which enforce validation, hashing, and
redaction). The web layer is for browsing and reporting only.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import mimetypes
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

# ── Ensure CSV files are served with the correct MIME type ──────────
# Our download routes set ``media_type="text/csv"`` explicitly, but
# Python's ``mimetypes`` module is the fallback for any ``FileResponse``
# or ``StaticFiles`` mount that doesn't pass ``media_type``. In minimal
# containers or macOS the ``.csv`` extension can fall back to
# ``application/octet-stream``. Register ``text/csv`` explicitly so
# every code path produces the right ``Content-Type``.
mimetypes.init()
mimetypes.add_type("text/csv", ".csv")

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from starlette.staticfiles import StaticFiles

from profile_activity_core.analytics import build_activity_summary
from profile_activity_core.database import Database
from profile_activity_core.models import Activity, normalize_activity_type


REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "data"
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"

PLATFORMS: dict[str, dict[str, str]] = {
    "facebook": {
        "label": "Facebook",
        "db": str(DATA_DIR / "facebook" / "activity.db"),
        "cli_dir": str(REPO_ROOT / "facebook-activity-logger"),
        "import_cmd": "import-export",
        "description": "Posts, comments, reactions, shares, and pages activity.",
    },
    "x": {
        "label": "X",
        "db": str(DATA_DIR / "x" / "activity.db"),
        "cli_dir": str(REPO_ROOT / "x-activity-logger"),
        "import_cmd": "import-archive",
        "description": "Tweets, replies, likes, reposts, bookmarks, and DMs metadata.",
    },
    "linkedin": {
        "label": "LinkedIn",
        "db": str(DATA_DIR / "linkedin" / "activity.db"),
        "cli_dir": str(REPO_ROOT / "linkedin-activity-logger"),
        "import_cmd": "import-archive",
        "description": "Posts, comments, connections, shares, and search history.",
    },
    "instagram": {
        "label": "Instagram",
        "db": str(DATA_DIR / "instagram" / "activity.db"),
        "cli_dir": str(REPO_ROOT / "url_collector.py"),
        "import_cmd": "import-archive",
        "description": "Public page posts, captions, and profile data from URL collector scraping.",
    },
}

MAX_UPLOAD_BYTES = 200 * 1024 * 1024  # 200 MB cap per import
IMPORT_TIMEOUT_SECONDS = 300

# Maps the dashboard's platform nickname (the segment in
# /api/platforms/{name}/...) to the literal source label the per-platform
# importer writes into the activities.source column. Push the right one down
# to Database.iter_activities when filtering by source.
SOURCE_LABELS: dict[str, str] = {
    "facebook": "facebook_export",
    "x": "x_archive",
    "linkedin": "linkedin_archive",
    "instagram": "instagram_scrape",
}

# Auth gating. Read once at module load. Set DASHBOARD_TOKEN for bearer-token
# auth, or both DASHBOARD_USERNAME and DASHBOARD_PASSWORD for HTTP Basic.
# With none of them set the dashboard stays open (suitable for localhost dev).
AUTH_REALM = "Dashboard"


def _load_auth_config() -> dict[str, Any] | None:
    token = os.environ.get("DASHBOARD_TOKEN", "").strip()
    if token:
        return {"scheme": "bearer", "token": token}
    username = os.environ.get("DASHBOARD_USERNAME", "").strip()
    password = os.environ.get("DASHBOARD_PASSWORD", "").strip()
    if username and password:
        return {"scheme": "basic", "username": username, "password": password}
    return None


_AUTH_CONFIG = _load_auth_config()


def _unauthorized(detail: str, scheme: str) -> HTTPException:
    return HTTPException(
        status_code=401,
        detail=detail,
        headers={"WWW-Authenticate": f'{scheme} realm="{AUTH_REALM}"'},
    )


def require_auth(request: Request) -> None:
    """FastAPI dependency that enforces the configured auth scheme on every route.

    Bearer is checked first (``Authorization: Bearer <token>``); basic auth
    (``Authorization: Basic <base64(user:pass)>``) is the alternative. When
    no env vars are set the dependency is a no-op so localhost dev still works.
    All comparisons use ``secrets.compare_digest`` to avoid timing leaks.
    """
    if _AUTH_CONFIG is None:
        return
    # Exempt the liveness probe so orchestrators (start.sh readiness probe,
    # k8s liveness, reverse-proxy upstreams, port scanners) can confirm
    # uvicorn is up without carrying credentials. The route returns only a
    # static {"status":"ok",...} dict, so omitting auth here leaks no
    # operational information.
    if request.url.path == "/api/health":
        return

    scheme = _AUTH_CONFIG["scheme"]
    auth_header = request.headers.get("Authorization", "").strip()

    if scheme == "bearer":
        if not auth_header.startswith("Bearer "):
            raise _unauthorized("Missing Authorization header", "Bearer")
        presented = auth_header[len("Bearer ") :].strip()
        if not presented or not secrets.compare_digest(
            presented.encode("utf-8"),
            _AUTH_CONFIG["token"].encode("utf-8"),
        ):
            raise _unauthorized("Invalid bearer token", "Bearer")
        return

    # basic
    if not auth_header.startswith("Basic "):
        raise _unauthorized("Missing Authorization header", "Basic")
    encoded = auth_header[len("Basic ") :].strip()
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except Exception as exc:
        raise _unauthorized(f"Malformed Basic credentials ({exc})", "Basic")
    if ":" not in decoded:
        raise _unauthorized("Malformed Basic credentials", "Basic")
    presented_user, _, presented_pass = decoded.partition(":")
    user_ok = secrets.compare_digest(
        presented_user.encode("utf-8"),
        _AUTH_CONFIG["username"].encode("utf-8"),
    )
    pass_ok = secrets.compare_digest(
        presented_pass.encode("utf-8"),
        _AUTH_CONFIG["password"].encode("utf-8"),
    )
    if not (user_ok and pass_ok):
        raise _unauthorized("Invalid username or password", "Basic")


# ═══ Scheduled Collector State ═══════════════════════════════════════
_schedule_enabled = os.environ.get("COLLECTOR_SCHEDULE_ENABLED", "").strip() == "1"
_schedule_interval = int(os.environ.get("COLLECTOR_SCHEDULE_MINUTES", "60"))
_schedule_thread: threading.Thread | None = None
_schedule_stop = threading.Event()
_schedule_last_run: str | None = None
_schedule_last_result: str | None = None


def _schedule_loop():
    """Background thread: periodically run the URL collector."""
    global _schedule_last_run, _schedule_last_result
    while not _schedule_stop.is_set():
        _schedule_stop.wait(_schedule_interval * 60)
        if _schedule_stop.is_set():
            break
        try:
            proc = subprocess.run(
                [sys.executable, COLLECTOR_SCRIPT, "collect", "--all"],
                capture_output=True, text=True, timeout=120,
                cwd=str(REPO_ROOT),
            )
            _schedule_last_run = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            _schedule_last_result = (proc.stdout.strip() or proc.stderr.strip())[-500:]
            if proc.returncode == 0:
                # Run CSV + Markdown exports after successful collection
                subprocess.run(
                    [sys.executable, COLLECTOR_SCRIPT, "export"],
                    capture_output=True, text=True, timeout=30,
                    cwd=str(REPO_ROOT),
                )
                subprocess.run(
                    [sys.executable, COLLECTOR_SCRIPT, "export", "--format", "md"],
                    capture_output=True, text=True, timeout=30,
                    cwd=str(REPO_ROOT),
                )
        except Exception as e:
            _schedule_last_run = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            _schedule_last_result = f"Error: {e}"


def _start_scheduler():
    global _schedule_thread, _schedule_stop, _schedule_enabled
    if _schedule_thread and _schedule_thread.is_alive():
        return
    _schedule_stop.clear()
    _schedule_enabled = True
    _schedule_thread = threading.Thread(target=_schedule_loop, daemon=True)
    _schedule_thread.start()
    print(f"[scheduler] Started — collecting every {_schedule_interval} minutes")


def _stop_scheduler():
    global _schedule_enabled
    _schedule_stop.set()
    _schedule_enabled = False
    print("[scheduler] Stopped")


app = FastAPI(
    title="Audify Dashboard",
    version="0.1.0",
    description=(
        "Local-first web dashboard for browsing normalized social profile "
        "activity stored by the Audify CLI tools."
    ),
    dependencies=[Depends(require_auth)],
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _activity_dict(activity: Activity) -> dict[str, Any]:
    # Activity.to_dict() returns primitives for every field including
    # metadata (a plain dict on the dataclass), so it is JSON-safe by construction.
    return activity.to_dict()


def _open_platform_db(name: str) -> Database | None:
    info = PLATFORMS.get(name)
    if info is None:
        raise HTTPException(status_code=404, detail=f"Unknown platform: {name}")
    db_path = Path(info["db"])
    if not db_path.exists():
        # Missing DB is not an error; surface empty summaries instead.
        return None
    return Database(db_path, strict_validation=False)


def _platform_status(name: str) -> dict[str, Any]:
    info = PLATFORMS[name]
    db_path = Path(info["db"])
    return {
        "name": name,
        "label": info["label"],
        "description": info["description"],
        "db_path": str(db_path),
        "initialized": db_path.exists(),
        "size_bytes": db_path.stat().st_size if db_path.exists() else 0,
    }


def _aggregate_summary() -> dict[str, Any]:
    totals: dict[str, int] = {}
    per_platform: dict[str, dict[str, int]] = {}
    grand_total = 0
    for name in PLATFORMS:
        db = _open_platform_db(name)
        if db is None:
            per_platform[name] = {}
            continue
        try:
            counts = db.get_activity_counts()
        except Exception:
            counts = {}
        per_platform[name] = counts
        grand_total += sum(counts.values())
        for activity_type, count in counts.items():
            totals[activity_type] = totals.get(activity_type, 0) + count
    return {
        "grand_total": grand_total,
        "totals_by_type": dict(sorted(totals.items(), key=lambda item: (-item[1], item[0]))),
        "per_platform": per_platform,
    }


def _iter_activities(
    sources: Iterable[str] | None,
    activity_type: str | None,
    limit: int,
    offset: int = 0,
) -> list[Activity]:
    """Merge a SQL-pushed page from each platform into one sorted slice.

    Each platform's database is queried with ``Database.iter_activities``
    using a hard ``limit + offset`` ceiling so the hot path stays bounded
    regardless of how large any single archive grows. The merged result is
    then sliced in Python to drop the first ``offset`` rows and return the
    next ``limit``.
    """
    selected = list(sources) if sources else list(PLATFORMS)
    fetch_limit = limit + offset
    out: list[Activity] = []
    for name in selected:
        db = _open_platform_db(name)
        if db is None:
            continue
        out.extend(
            db.iter_activities(
                source=SOURCE_LABELS[name],
                activity_type=activity_type,
                limit=fetch_limit,
                offset=0,
            )
        )
    out.sort(key=lambda a: (a.created_at or "", a.id), reverse=True)
    return out[offset : offset + limit]


# Reverse map: importer's ``source`` literal -> dashboard platform nickname.
SOURCE_TO_PLATFORM: dict[str, str] = {v: k for k, v in SOURCE_LABELS.items()}


def _list_recent_imports(per_platform: int = 20, total_limit: int = 30) -> list[dict[str, Any]]:
    """Return the most recent ``imports`` rows across every platform's DB.

    Each platform's SQLite holds its own ``imports`` table. We pull the
    newest ``per_platform`` rows from each, sort by id descending, and
    trim to ``total_limit`` so a single platform with many runs can't
    crowd out the others. The platform nickname + label are pre-computed
    so the template can render the right badge without re-doing the mapping.
    """
    rows: list[dict[str, Any]] = []
    for name in PLATFORMS:
        db = _open_platform_db(name)
        if db is None:
            continue
        with db.connection() as conn:
            conn.row_factory = sqlite3.Row
            db_rows = conn.execute(
                "SELECT id, source, import_path, started_at, finished_at, "
                "status, items_found, items_imported, error "
                "FROM imports ORDER BY id DESC LIMIT ?",
                (per_platform,),
            ).fetchall()
        for r in db_rows:
            row = dict(r)
            row["_platform"] = SOURCE_TO_PLATFORM.get(row.get("source", ""), name)
            row["_platform_label"] = PLATFORMS.get(row["_platform"], {}).get(
                "label", row["_platform"]
            )
            rows.append(row)
    rows.sort(key=lambda x: x.get("id", 0), reverse=True)
    return rows[:total_limit]


# ---------------------------------------------------------------------------
# Page routes
# ---------------------------------------------------------------------------


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> HTMLResponse:
    summary = _aggregate_summary()
    platform_statuses = [_platform_status(name) for name in PLATFORMS]
    recent = _iter_activities(sources=None, activity_type=None, limit=25)
    imports = _list_recent_imports()
    csv_reports = _list_csv_reports()
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "platforms": platform_statuses,
            "summary": summary,
            "recent": [_activity_dict(a) for a in recent],
            "platform_keys": list(PLATFORMS.keys()),
            "imports": imports,
            "csv_reports": csv_reports,
        },
    )


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "audify-dashboard",
        "port": 7171,
    }


@app.get("/api/platforms")
def list_platforms() -> dict[str, Any]:
    return {"platforms": [_platform_status(name) for name in PLATFORMS]}


@app.get("/api/platforms/{name}/summary")
def platform_summary(name: str) -> dict[str, Any]:
    db = _open_platform_db(name)
    if db is None:
        return {
            "platform": name,
            "initialized": False,
            "summary": {
                "total_activities": 0,
                "counts_by_type": {},
            },
        }
    summary = build_activity_summary(db)
    return {
        "platform": name,
        "initialized": True,
        "summary": summary,
        "raw_item_count": db.get_raw_item_count(),
        "counts_by_type": db.get_activity_counts(),
    }


@app.get("/api/activities")
def list_activities(
    source: str | None = Query(default=None, description="facebook, x, or linkedin"),
    type: str | None = Query(default=None, description="normalized activity type"),
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0, le=10000),
) -> dict[str, Any]:
    sources: list[str] | None = None
    if source:
        if source not in PLATFORMS:
            raise HTTPException(status_code=400, detail=f"Unknown source: {source}")
        sources = [source]
    activities = _iter_activities(
        sources=sources, activity_type=type, limit=limit, offset=offset
    )
    return {
        "count": len(activities),
        "filters": {"source": source, "type": type, "limit": limit, "offset": offset},
        "activities": [_activity_dict(a) for a in activities],
    }


@app.get("/api/activities/{activity_id}")
def get_activity(activity_id: str) -> dict[str, Any]:
    for name in PLATFORMS:
        db = _open_platform_db(name)
        if db is None:
            continue
        with db.connection() as conn:
            cursor = conn.execute(
                "SELECT id, source, activity_type, title, body, url, created_at, "
                "updated_at, actor, target, metadata FROM activities WHERE id = ?",
                (activity_id,),
            )
            db_row = cursor.fetchone()
        if db_row is not None:
            return _activity_dict(Activity.from_db_row(dict(db_row)))
    raise HTTPException(status_code=404, detail="activity not found")


@app.get("/api/summary")
def overall_summary() -> dict[str, Any]:
    return _aggregate_summary()


# ---------------------------------------------------------------------------
# Import endpoints
# ---------------------------------------------------------------------------


def _safe_extract_zip(zf: zipfile.ZipFile, staging_dir: Path) -> list[str]:
    """Extract a Zip into ``staging_dir`` while rejecting zip-slip entries.

    Returns the list of extracted file names (relative to staging_dir).
    Raises HTTPException(400) if any entry would escape the staging dir
    or uses an absolute path.
    """
    extracted: list[str] = []
    staging_resolved = staging_dir.resolve()
    for member in zf.infolist():
        name = member.filename
        if name.startswith("/") or ".." in Path(name).parts:
            raise HTTPException(
                status_code=400,
                detail=f"Refusing zip entry with unsafe path: {name!r}",
            )
        target = (staging_dir / name).resolve()
        if not str(target).startswith(str(staging_resolved)):
            raise HTTPException(
                status_code=400,
                detail=f"Refusing zip entry that escapes staging dir: {name!r}",
            )
        zf.extract(member, staging_dir)
        extracted.append(name)
    return extracted


logger = logging.getLogger("web.app")


def _run_import_subprocess(
    cli_dir: str,
    import_cmd: str,
    staging_dir: Path,
    target_db_path: str,
) -> dict[str, Any]:
    """Invoke the per-platform CLI importer and return its JSON output."""
    # Re-use the same interpreter uvicorn is running on so the
    # subprocess finds profile_activity_core on the same PYTHONPATH
    # and works on Debian where /usr/bin/python is not installed.
    cmd = [
        sys.executable,
        "-m",
        "src.main",
        import_cmd,
        "--path",
        str(staging_dir),
    ]
    # Force the subprocess to write into the dashboard's SQLite db
    # instead of the per-platform default (which would otherwise land
    # in <cli_dir>/<platform>_activity.db and not be visible here).
    env = {
        **os.environ,
        "DATABASE_PATH": target_db_path,
    }
    try:
        proc = subprocess.run(
            cmd,
            cwd=cli_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=IMPORT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(
            status_code=504,
            detail=f"Import timed out after {IMPORT_TIMEOUT_SECONDS}s",
        ) from exc

    if proc.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail={
                "message": "importer exited non-zero",
                "exit_code": proc.returncode,
                "stderr": proc.stderr.strip(),
                "stderr_truncated": len(proc.stderr) > 4000,
                "stdout": proc.stdout.strip()[-2000:],
            },
        )

    # The CLI prints json.dumps(result, indent=2) to stdout on success.
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=500,
            detail={
                "message": "importer stdout was not valid JSON",
                "stderr": proc.stderr.strip()[-2000:],
                "stdout": proc.stdout.strip(),
            },
        ) from exc


@app.post("/api/platforms/{name}/import")
async def import_archive(
    name: str,
    file: UploadFile = File(..., description="ZIP archive exported by the platform"),
) -> dict[str, Any]:
    info = PLATFORMS.get(name)
    if info is None:
        raise HTTPException(status_code=404, detail=f"Unknown platform: {name}")

    if file.filename and not file.filename.lower().endswith(".zip"):
        raise HTTPException(
            status_code=400,
            detail=f"Upload must be a ZIP archive (got {file.filename!r})",
        )

    # Read the body into memory in a size-bounded way; UploadFile already
    # spools to disk past a few MB, so we just cap the total.
    contents = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(contents) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Upload exceeds maximum of {MAX_UPLOAD_BYTES} bytes",
        )
    if not contents:
        raise HTTPException(status_code=400, detail="Empty upload")

    staging_dir = DATA_DIR / name / "uploads" / uuid.uuid4().hex
    staging_dir.mkdir(parents=True, exist_ok=True)

    try:
        with zipfile.ZipFile(io.BytesIO(contents)) as zf:
            extracted = _safe_extract_zip(zf, staging_dir)
        if not extracted:
            raise HTTPException(status_code=400, detail="ZIP contained no files")

        result = _run_import_subprocess(
            cli_dir=info["cli_dir"],
            import_cmd=info["import_cmd"],
            staging_dir=staging_dir,
            target_db_path=info["db"],
        )
    except HTTPException:
        raise
    except zipfile.BadZipFile as exc:
        raise HTTPException(status_code=400, detail=f"Not a valid ZIP file: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - surface anything else to the user
        raise HTTPException(
            status_code=500,
            detail={"message": "import failed", "error": str(exc)},
        ) from exc

    # Happy path: the importer already wrote to SQLite and returned a JSON
    # ``result. The staging dir was only used as input to the subprocess;
    # now that the data is committed, drop the extracted files so they
    # don't accumulate forever. ``ignore_errors=True`` because a missing
    # dir (e.g. concurrent cleanup) is fine, and a failed unlink shouldn't
    # turn an otherwise-successful import into a 500 response. Callers
    # that want to keep the archive on disk for re-import can set
    # ``DASHBOARD_KEEP_STAGING_ON_SUCCESS=1``; the manual cleanup
    # endpoint will still sweep it later.
    if not _should_keep_staging_on_success():
        shutil.rmtree(staging_dir, ignore_errors=True)

    return {
        "platform": name,
        "staging_dir": str(staging_dir),
        "extracted_files": extracted,
        "result": result,
    }


# Module-level toggle: setting ``DASHBOARD_KEEP_STAGING_ON_SUCCESS=1`` keeps
# the extracted archive on disk after a successful import so it's available
# for re-import without re-uploading. Off by default; the manual cleanup
# endpoint is the recommended way to garbage-collect anything that lingers.
def _should_keep_staging_on_success() -> bool:
    return os.environ.get("DASHBOARD_KEEP_STAGING_ON_SUCCESS", "").strip() == "1"


def _list_staging_dirs(platform: str | None = None) -> list[Path]:
    """Return every staging dir under ``data/<platform>/uploads/`` (one level deep)."""
    roots: list[Path] = []
    platforms = [platform] if platform else list(PLATFORMS)
    for name in platforms:
        uploads = DATA_DIR / name / "uploads"
        if not uploads.is_dir():
            continue
        for child in uploads.iterdir():
            if child.is_dir():
                roots.append(child)
    return roots


def _cleanup_staging_dirs(
    platform: str | None = None,
    older_than_seconds: float | None = None,
) -> dict[str, Any]:
    """Remove staging dirs that match the platform / age filter.

    Returns a summary suitable for a JSON response: counts of deleted vs
    kept dirs, total bytes freed, and the explicit lists so the caller
    can audit what was removed. ``older_than_seconds=None`` means "all
    matching dirs" and is what the endpoint defaults to (the safety
    lever is the explicit ``older_than`` query param).
    """
    deleted: list[str] = []
    kept: list[str] = []
    total_bytes_freed = 0
    now = time.time()
    for staging_dir in _list_staging_dirs(platform):
        try:
            mtime = staging_dir.stat().st_mtime
            size = sum(p.stat().st_size for p in staging_dir.rglob("*") if p.is_file())
        except FileNotFoundError:
            continue
        if older_than_seconds is not None and (now - mtime) < older_than_seconds:
            kept.append(str(staging_dir))
            continue
        shutil.rmtree(staging_dir, ignore_errors=True)
        if not staging_dir.exists():
            deleted.append(str(staging_dir))
            total_bytes_freed += size
        else:
            # rmtree(errno) -- couldn't remove; surface to the caller
            kept.append(str(staging_dir))
    return {
        "scope": {"platform": platform, "older_than_seconds": older_than_seconds},
        "deleted_count": len(deleted),
        "kept_count": len(kept),
        "bytes_freed": total_bytes_freed,
        "deleted_dirs": deleted,
        "kept_dirs": kept,
    }


@app.post("/api/uploads/cleanup")
def cleanup_uploads(
    platform: str | None = Query(
        default=None,
        description="Filter to a single platform (facebook, x, linkedin); omit to clean all.",
    ),
    older_than_seconds: int | None = Query(
        default=None,
        ge=0,
        description=(
            "Only remove dirs whose mtime is older than this many seconds. "
            "Omit to remove all matching dirs."
        ),
    ),
) -> dict[str, Any]:
    """Garbage-collect ``data/<platform>/uploads/<uuid>/`` staging dirs.

    Successful imports auto-prune their staging dir (no need to call this
    for the happy path); this endpoint is here for stale staging dirs
    that linger from failed imports, killed subprocesses, or callers
    who set ``DASHBOARD_KEEP_STAGING_ON_SUCCESS=1`` for debugging.
    """
    if platform is not None and platform not in PLATFORMS:
        raise HTTPException(status_code=404, detail=f"Unknown platform: {platform}")
    return _cleanup_staging_dirs(platform=platform, older_than_seconds=older_than_seconds)


@app.get("/api/imports")
def recent_imports() -> dict[str, Any]:
    """Return the most recent import rows for every platform.

    Backed by ``_list_recent_imports`` so the JSON response and the HTML
    dashboard show the exact same set of rows; the helper's underscore
    keys are template-only decoration stripped here so the public schema
    stays stable.
    """
    rows = _list_recent_imports()
    public_rows = [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]
    return {"imports": public_rows}


# ---------------------------------------------------------------------------
# CSV Report endpoints
# ---------------------------------------------------------------------------

REPORTS_DIR = REPO_ROOT / "reports"


def _list_csv_reports() -> list[dict[str, Any]]:
    """Shared helper: list CSV reports with consistent metadata."""
    reports: list[dict[str, Any]] = []
    if REPORTS_DIR.is_dir():
        for csv_file in sorted(REPORTS_DIR.glob("*.csv")):
            stat = csv_file.stat()
            reports.append({
                "filename": csv_file.name,
                "size_bytes": stat.st_size,
                "size_kb": round(stat.st_size / 1024, 1),
                "modified": time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime(stat.st_mtime)
                ),
            })
    return reports


@app.get("/api/reports/csv")
def list_csv_reports() -> dict[str, Any]:
    """List available CSV report files with metadata."""
    reports = _list_csv_reports()
    return {"reports": reports, "count": len(reports)}


@app.get("/api/reports/csv/{filename}")
def download_csv_report(filename: str) -> FileResponse:
    """Serve a CSV report file for download."""
    safe_name = Path(filename).name  # prevent directory traversal
    file_path = REPORTS_DIR / safe_name
    if not file_path.is_file() or file_path.suffix.lower() != ".csv":
        raise HTTPException(status_code=404, detail="CSV report not found")
    return FileResponse(
        path=str(file_path),
        media_type="text/csv",
        filename=safe_name,
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


# ---------------------------------------------------------------------------
# URL Collector endpoints
# ---------------------------------------------------------------------------

COLLECTOR_SCRIPT = str(REPO_ROOT / "url_collector.py")


@app.get("/api/collect/tracked")
def list_tracked_urls() -> dict[str, Any]:
    """List all tracked URLs and their collection status."""
    try:
        proc = subprocess.run(
            [sys.executable, COLLECTOR_SCRIPT, "list", "--json"],
            capture_output=True, text=True, timeout=15,
            cwd=str(REPO_ROOT),
        )
        data = json.loads(proc.stdout)
        return {"success": True, "tracked": data.get("tracked", []), "count": data.get("count", 0)}
    except Exception as e:
        return {"success": False, "error": str(e), "tracked": []}


@app.post("/api/collect/add")
async def add_tracked_url(request: Request) -> dict[str, Any]:
    """Add a URL to the tracker."""
    body = await request.json()
    url = (body or {}).get("url", "").strip()
    label = (body or {}).get("label", "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="url is required")
    try:
        cmd = [sys.executable, COLLECTOR_SCRIPT, "add", url]
        if label:
            cmd.extend(["--label", label])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, cwd=str(REPO_ROOT))
        return {"success": True, "output": proc.stdout.strip()}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/api/collect/run")
async def run_collector(request: Request) -> dict[str, Any]:
    """Trigger collection for all pending URLs, or a specific url_id."""
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    url_id = (body or {}).get("url_id")
    try:
        cmd = [sys.executable, COLLECTOR_SCRIPT, "collect"]
        if url_id is not None:
            cmd.append(str(url_id))
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, cwd=str(REPO_ROOT))
        return {"success": True, "output": proc.stdout.strip()[-2000:]}
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "Collection timed out (120s)"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/api/collect/paste")
async def paste_content(request: Request) -> dict[str, Any]:
    """Paste raw page/group content manually for a tracked URL."""
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    url_id = (body or {}).get("url_id")
    content = (body or {}).get("content", "").strip()
    author = (body or {}).get("author", "Pasted").strip() or "Pasted"
    if not url_id or not content:
        raise HTTPException(status_code=400, detail="url_id and content are required")
    try:
        proc = subprocess.run(
            [sys.executable, COLLECTOR_SCRIPT, "paste", str(url_id), "--author", author],
            input=content, text=True, capture_output=True, timeout=30,
            cwd=str(REPO_ROOT),
        )
        if proc.returncode != 0:
            return {"success": False, "error": proc.stderr.strip() or "paste failed"}
        return {"success": True, "output": proc.stdout.strip()}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.get("/api/collect/leads")
def export_leads(
    fmt: str = Query(default="json", description="Export format: json, csv, md"),
    limit: int = Query(default=100, ge=1, le=10000, description="Page size"),
    offset: int = Query(default=0, ge=0, le=100000, description="Page offset"),
) -> dict[str, Any]:
    """Export a deduplicated leads list (authors, profile URLs, contacts).

    Paginated via ``limit`` and ``offset``. The JSON format response includes
    ``total`` (total leads count), ``page`` (limit/offset/count), and
    ``has_more`` for pagination awareness. CSV and MD formats write to disk.
    """
    try:
        proc = subprocess.run(
            [sys.executable, COLLECTOR_SCRIPT, "leads-export",
             "--format", fmt, "--limit", str(limit), "--offset", str(offset)],
            capture_output=True, text=True, timeout=30,
            cwd=str(REPO_ROOT),
        )
        if proc.returncode != 0:
            return {"success": False, "error": proc.stderr.strip() or "Export failed"}

        # For JSON format, parse the output file to return structured pagination info
        if fmt == "json":
            json_path = REPORTS_DIR / "leads.json"
            if json_path.exists():
                with open(json_path) as f:
                    data = json.load(f)
                return {"success": True, **data}
            return {"success": True, "output": proc.stdout.strip()}

        return {"success": True, "output": proc.stdout.strip()}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.get("/api/collect/csv/leads.csv")
def download_leads_csv() -> FileResponse:
    """Download the leads CSV report."""
    file_path = REPORTS_DIR / "leads.csv"
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="No leads data yet — run leads-export first")
    return FileResponse(
        path=str(file_path),
        media_type="text/csv",
        filename="leads.csv",
        headers={"Content-Disposition": 'attachment; filename="leads.csv"'},
    )


@app.post("/api/collect/bulk-add")
async def bulk_add_csv(
    file: UploadFile = File(..., description="CSV file with url,label columns"),
    collect: bool = Query(default=True, description="Auto-collect after adding"),
) -> dict[str, Any]:
    """Upload a CSV file to bulk-add URLs, then optionally collect."""
    if file.filename and not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail=f"File must be .csv (got {file.filename!r})")
    try:
        contents = await file.read(10 * 1024 * 1024 + 1)
        if len(contents) > 10 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="File exceeds 10 MB maximum")
        content = contents.decode("utf-8-sig", errors="replace")
        if not content.strip():
            raise HTTPException(status_code=400, detail="File is empty")

        # Write to a temp file so url_collector.py can read it
        import tempfile
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False, encoding="utf-8") as tmp:
            tmp.write(content)
            tmp_path = tmp.name

        try:
            cmd = [sys.executable, COLLECTOR_SCRIPT, "bulk-add", tmp_path]
            if collect:
                cmd.append("--collect")
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, cwd=str(REPO_ROOT))
        finally:
            # Clean up temp file even on timeout/error
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except Exception:
                pass

        return {
            "success": proc.returncode == 0,
            "output": proc.stdout.strip()[-2000:],
            "stderr": proc.stderr.strip()[-500:] if proc.stderr else "",
            "filename": file.filename,
        }
    except HTTPException:
        raise
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "Bulk-add timed out (300s)"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/api/collect/paste-file")
async def paste_file(
    file: UploadFile = File(..., description=".txt file with posts separated by blank lines"),
    url_id: int = Query(..., description="Tracked URL ID to associate posts with"),
    author: str = Query(default="Pasted", description="Author name for all posts"),
) -> dict[str, Any]:
    """Upload a .txt file and parse its content into posts for a tracked URL."""
    if file.filename and not file.filename.lower().endswith((".txt", ".text", ".csv")):
        raise HTTPException(status_code=400, detail=f"File must be .txt or .csv (got {file.filename!r})")
    try:
        contents = await file.read(10 * 1024 * 1024 + 1)  # 10 MB cap
        if len(contents) > 10 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="File exceeds 10 MB maximum")
        content = contents.decode("utf-8", errors="replace")
        if not content.strip():
            raise HTTPException(status_code=400, detail="File is empty")
        proc = subprocess.run(
            [sys.executable, COLLECTOR_SCRIPT, "paste", str(url_id), "--author", author],
            input=content, text=True, capture_output=True, timeout=60,
            cwd=str(REPO_ROOT),
        )
        if proc.returncode != 0:
            return {"success": False, "error": proc.stderr.strip() or "paste failed"}
        return {"success": True, "output": proc.stdout.strip(), "filename": file.filename}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.get("/api/collect/posts")
def list_collected_posts() -> dict[str, Any]:
    """List all collected posts from tracked URLs."""
    try:
        proc = subprocess.run(
            [sys.executable, COLLECTOR_SCRIPT, "export", "--format", "json"],
            capture_output=True, text=True, timeout=15,
            cwd=str(REPO_ROOT),
        )
        json_path = REPORTS_DIR / "collected_posts.json"
        if json_path.exists():
            with open(json_path) as f:
                posts = json.load(f)
            return {"success": True, "posts": posts, "count": len(posts)}
        return {"success": True, "posts": [], "count": 0}
    except Exception as e:
        return {"success": False, "error": str(e), "posts": []}


@app.get("/api/collect/csv/{filename}")
def download_collected_csv(filename: str) -> FileResponse:
    """Download a collected posts CSV report."""
    safe_name = Path(filename).name
    valid_names = (
        "collected_posts.csv", "collected_linkedin.csv", "collected_facebook.csv",
        "collected_teams.csv", "collected_instagram.csv", "collected_whatsapp.csv",
        "provider_directory.csv", "bulk-urls-template.csv",
    )
    if safe_name not in valid_names:
        raise HTTPException(status_code=404, detail="Report not found")
    file_path = REPORTS_DIR / safe_name
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="No collected data yet — run collection first")
    return FileResponse(
        path=str(file_path),
        media_type="text/csv",
        filename=safe_name,
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@app.post("/api/collect/export-md")
async def export_collected_markdown() -> dict[str, Any]:
    """Generate Markdown report(s) from collected posts."""
    try:
        proc = subprocess.run(
            [sys.executable, COLLECTOR_SCRIPT, "export", "--format", "md"],
            capture_output=True, text=True, timeout=30,
            cwd=str(REPO_ROOT),
        )
        if proc.returncode != 0:
            return {"success": False, "error": proc.stderr.strip() or "Export failed"}
        files = []
        for pattern in ["collected_posts.md", "collected_linkedin.md", "collected_facebook.md", "collected_teams.md", "collected_instagram.md", "collected_whatsapp.md", "provider_directory.md"]:
            fp = REPORTS_DIR / pattern
            if fp.is_file():
                files.append({
                    "filename": fp.name,
                    "size_kb": round(fp.stat().st_size / 1024, 1),
                    "url": f"/api/collect/md/{fp.name}",
                })
        return {"success": True, "output": proc.stdout.strip(), "files": files}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.get("/api/collect/md/{filename}")
def download_collected_markdown(filename: str) -> FileResponse:
    """Download a collected posts Markdown report."""
    safe_name = Path(filename).name
    valid_names = (
        "collected_posts.md", "collected_linkedin.md", "collected_facebook.md",
        "collected_teams.md", "collected_instagram.md", "collected_whatsapp.md", "provider_directory.md",
    )
    if safe_name not in valid_names:
        raise HTTPException(status_code=404, detail="Report not found")
    file_path = REPORTS_DIR / safe_name
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="No collected data yet — run collection first")
    return FileResponse(
        path=str(file_path),
        media_type="text/markdown; charset=utf-8",
        filename=safe_name,
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@app.post("/api/collect/export-pdf")
async def export_collected_pdf() -> dict[str, Any]:
    """Generate PDF report(s) from collected posts."""
    try:
        proc = subprocess.run(
            [sys.executable, COLLECTOR_SCRIPT, "export", "--format", "pdf"],
            capture_output=True, text=True, timeout=60,
            cwd=str(REPO_ROOT),
        )
        if proc.returncode != 0:
            return {"success": False, "error": proc.stderr.strip() or "Export failed"}
        files = []
        for pattern in ["collected_posts.pdf", "collected_linkedin.pdf", "collected_facebook.pdf", "collected_teams.pdf", "collected_instagram.pdf", "collected_whatsapp.pdf", "provider_directory.pdf"]:
            fp = REPORTS_DIR / pattern
            if fp.is_file():
                files.append({
                    "filename": fp.name,
                    "size_kb": round(fp.stat().st_size / 1024, 1),
                    "url": f"/api/collect/pdf/{fp.name}",
                })
        return {"success": True, "output": proc.stdout.strip(), "files": files}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.get("/api/collect/pdf/{filename}")
def download_collected_pdf(filename: str) -> FileResponse:
    """Download a collected posts PDF report."""
    safe_name = Path(filename).name
    valid_names = (
        "collected_posts.pdf", "collected_linkedin.pdf", "collected_facebook.pdf",
        "collected_teams.pdf", "collected_instagram.pdf", "collected_whatsapp.pdf", "provider_directory.pdf",
    )
    if safe_name not in valid_names:
        raise HTTPException(status_code=404, detail="Report not found")
    file_path = REPORTS_DIR / safe_name
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="No collected data yet — run collection first")
    return FileResponse(
        path=str(file_path),
        media_type="application/pdf",
        filename=safe_name,
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


# ---------------------------------------------------------------------------
# Provider Directory endpoints
# ---------------------------------------------------------------------------

@app.get("/api/provider/directory")
def list_providers(
    platform_type: str | None = Query(default=None, description="voip, sms, whatsapp, cloud"),
    country: str | None = Query(default=None, description="Country filter"),
) -> dict[str, Any]:
    """List all providers in the directory with optional filters."""
    init_db()
    conn = get_db()
    _init_provider_db(conn)

    conditions: list[str] = []
    params: list[Any] = []
    if platform_type:
        conditions.append("platform_type = ?")
        params.append(platform_type)
    if country:
        conditions.append("country = ?")
        params.append(country)

    sql = "SELECT * FROM provider_directory"
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY company_name ASC"

    rows = conn.execute(sql, params).fetchall()
    conn.close()

    providers = [dict(r) for r in rows]
    for p in providers:
        p["metadata"] = json.loads(p.get("metadata", "{}"))

    return {"providers": providers, "count": len(providers)}


@app.post("/api/provider/collect")
def trigger_provider_collect() -> dict[str, Any]:
    """Trigger collection of provider data from tracked URLs and built-in sites."""
    try:
        proc = subprocess.run(
            [sys.executable, COLLECTOR_SCRIPT, "provider", "collect"],
            capture_output=True, text=True, timeout=120,
            cwd=str(REPO_ROOT),
        )
        return {
            "success": True,
            "output": proc.stdout.strip()[-2000:],
            "stderr": proc.stderr.strip()[-500:] if proc.stderr else "",
        }
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "Provider collection timed out (120s)"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/api/provider/manual")
async def add_provider_manual(request: Request) -> dict[str, Any]:
    """Add a provider entry manually via JSON."""
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    company = (body or {}).get("company_name", "").strip()
    if not company:
        raise HTTPException(status_code=400, detail="company_name is required")

    entry: dict[str, Any] = {
        "company_name": company,
        "platform_type": (body or {}).get("platform_type", "voip"),
        "rate_info": (body or {}).get("rate_info", ""),
        "telegram_id": (body or {}).get("telegram_id", ""),
        "whatsapp_id": (body or {}).get("whatsapp_id", ""),
        "email": (body or {}).get("email", ""),
        "web_address": (body or {}).get("web_address", ""),
        "country": (body or {}).get("country", ""),
        "description": (body or {}).get("description", ""),
    }

    try:
        # Use environment to invoke the script
        proc = subprocess.run(
            [sys.executable, COLLECTOR_SCRIPT, "provider", "add", entry["web_address"] or "manual", "--label", company],
            capture_output=True, text=True, timeout=30,
            cwd=str(REPO_ROOT),
        )

        # Directly save to database
        conn = get_db()
        _init_provider_db(conn)
        saved = _save_providers(conn, [entry])
        conn.close()

        return {"success": True, "saved": saved, "company": company, "output": proc.stdout.strip()}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.get("/api/provider/export")
def export_provider_directory(
    fmt: str = Query(default="json", description="Export format: json, csv, md"),
) -> dict[str, Any]:
    """Export the provider directory in the requested format."""
    try:
        proc = subprocess.run(
            [sys.executable, COLLECTOR_SCRIPT, "provider", "export", "--format", fmt],
            capture_output=True, text=True, timeout=30,
            cwd=str(REPO_ROOT),
        )
        if proc.returncode != 0:
            return {"success": False, "error": proc.stderr.strip() or "Export failed"}
        return {"success": True, "output": proc.stdout.strip()}
    except Exception as e:
        return {"success": False, "error": str(e)}


# ═══ Import provider directory helpers (needed by the endpoints above) ═══
# These are imported lazily to avoid circular import issues with the url_collector module.

def _init_provider_db(conn: Any) -> None:
    """Ensure the provider_directory table exists (mirrors url_collector._init_provider_db)."""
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


def _save_providers(conn: Any, providers: list[dict]) -> int:
    """Save provider entries to the database (mirrors url_collector._save_providers)."""
    saved = 0
    now = datetime.now(timezone.utc).isoformat()
    for p in providers:
        company = (p.get("company_name") or "").strip()
        if not company:
            continue
        existing = conn.execute(
            "SELECT id FROM provider_directory WHERE company_name = ? AND (web_address = ? OR (web_address IS NULL AND ? IS NULL))",
            (company, p.get("web_address", ""), p.get("web_address", "")),
        ).fetchone()
        if existing:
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
                p.get("platform_type", "voip"), p.get("rate_info", ""),
                p.get("telegram_id", ""), p.get("whatsapp_id", ""),
                p.get("email", ""), p.get("web_address", ""),
                p.get("country", ""), p.get("description", ""),
                now, json.dumps(p.get("metadata", {}), ensure_ascii=True),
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
                    company, p.get("platform_type", "voip"),
                    p.get("rate_info", ""), p.get("telegram_id", ""),
                    p.get("whatsapp_id", ""), p.get("email", ""),
                    p.get("web_address", ""), p.get("country", ""),
                    p.get("description", ""), p.get("source_url", ""),
                    now, json.dumps(p.get("metadata", {}), ensure_ascii=True),
                ))
                saved += 1
            except Exception:
                continue
    conn.commit()
    return saved


# ═══ Helper: get urls.db connection for provider directory ═══

def get_db() -> Any:
    """Get a connection to urls.db (used for provider directory)."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DATA_DIR / "urls.db"))
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """No-op — the URL collector handles schema init for tracked_urls."""
    pass


# ---------------------------------------------------------------------------
# Collector Schedule endpoints
# ---------------------------------------------------------------------------

@app.get("/api/collect/schedule")
def get_schedule_status() -> dict[str, Any]:
    """Get the current scheduler status."""
    return {
        "enabled": _schedule_enabled,
        "interval_minutes": _schedule_interval,
        "last_run": _schedule_last_run,
        "last_result": _schedule_last_result,
    }


@app.get("/api/collect/cookies")
def get_collector_cookies() -> dict[str, Any]:
    """Return the current cookie status per platform (masked)."""
    try:
        proc = subprocess.run(
            [sys.executable, COLLECTOR_SCRIPT, "cookies", "list", "--json"],
            capture_output=True, text=True, timeout=10,
            cwd=str(REPO_ROOT),
        )
        data = json.loads(proc.stdout)
        return {"success": True, "cookies": data}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.put("/api/collect/cookies")
async def set_collector_cookies(request: Request) -> dict[str, Any]:
    """Store one or more platform cookies.

    Accepts JSON body like:
    ``{"linkedin": "li_at=...", "facebook": "c_user=...; xs=..."}``.
    Replaces only the provided keys; leaves others untouched.
    Send ``{"linkedin": ""}`` to clear a single platform.
    """
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    if not body:
        raise HTTPException(status_code=400, detail="JSON body required")

    valid_platforms = {"linkedin", "facebook", "instagram", "teams", "facebook_token", "instagram_token", "linkedin_token", "teams_token"}
    results: list[dict] = []

    for platform, value in body.items():
        if platform not in valid_platforms:
            continue
        try:
            if value:
                # Pass cookie via stdin so it never appears on the command
                # line (secrets in argv leak to /proc/<pid>/cmdline, ps,
                # and audit logs).
                proc = subprocess.run(
                    [sys.executable, COLLECTOR_SCRIPT, "cookies", "set", platform],
                    input=value, text=True, capture_output=True, timeout=10,
                    cwd=str(REPO_ROOT),
                )
            else:
                proc = subprocess.run(
                    [sys.executable, COLLECTOR_SCRIPT, "cookies", "clear", platform],
                    capture_output=True, text=True, timeout=10,
                    cwd=str(REPO_ROOT),
                )
            results.append({
                "platform": platform,
                "saved": proc.returncode == 0,
                "output": proc.stdout.strip(),
            })
        except Exception as e:
            results.append({"platform": platform, "saved": False, "error": str(e)})

    return {"success": True, "results": results}


@app.post("/api/collect/schedule")
async def set_schedule(request: Request) -> dict[str, Any]:
    """Start or stop the scheduled collector."""
    global _schedule_interval
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    action = (body or {}).get("action", "").strip().lower()
    interval = (body or {}).get("interval_minutes")

    if interval and isinstance(interval, int) and interval >= 1:
        _schedule_interval = interval

    if action == "start":
        _start_scheduler()
        return {"success": True, "enabled": True, "interval_minutes": _schedule_interval,
                "message": f"Scheduler started — running every {_schedule_interval} min"}
    elif action == "stop":
        _stop_scheduler()
        return {"success": True, "enabled": False,
                "message": "Scheduler stopped"}
    else:
        raise HTTPException(status_code=400, detail="action must be 'start' or 'stop'")


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main() -> None:
    """Console entry point so `python -m web.app` also works."""
    import uvicorn

    # Auto-start scheduled collector if configured
    if os.environ.get("COLLECTOR_SCHEDULE_ENABLED", "").strip() == "1":
        _start_scheduler()

    uvicorn.run(
        "web.app:app",
        host="0.0.0.0",
        port=7171,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
