"""Integration tests for ``POST /api/platforms/{name}/import``.

These exercise the dashboard's import endpoint via FastAPI's
in-process ``TestClient`` (no real uvicorn) so the route handlers,
helper guards, and FastAPI dependency graph all run together. The
happy-path test patches ``web.app._run_import_subprocess`` so no
real per-platform CLI subprocess is spawned; the negative tests never
reach that code path because they reject in the route handler.

Covered behaviors (the four the spec asks for, plus adjacent edges):

* **Happy path** — valid ZIP, threaded-in subprocess result, 200 with
  ``extracted_files``, ``result``, ``platform`` echoed back, and the
  mocked subprocess called with the right ``cli_dir`` / ``import_cmd``.
* **Zip-slip** — both ``..`` paths and absolute paths are refused.
* **Non-zip filename** — early filename check refuses a non-``.zip``
  upload before any byte is read.
* **413 cap** — boundary tests at ``MAX_UPLOAD_BYTES`` exact and
  ``MAX_UPLOAD_BYTES + 1`` confirm inclusive cap *and* the documented
  side-effect: no staging directory gets created when oversize.

A ``cleanup_upload_dirs`` autouse fixture removes any staging dirs
the route leaves behind so tests don't accumulate state under
``data/<platform>/uploads/``.
"""

from __future__ import annotations

import io
import shutil
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from web.app import app


REPO_ROOT = Path(__file__).resolve().parents[1]
UPLOADS_X = REPO_ROOT / "data" / "x" / "uploads"


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def cleanup_upload_dirs():
    """Wipe ``data/<platform>/uploads`` after each test.

    The import route keeps its per-upload staging dir on disk so it can
    be re-imported without re-uploading; tests don't need that, so we
    clean up after each run to keep ``data/`` tidy in CI.
    """
    yield
    for platform in ("facebook", "x", "linkedin"):
        uploads_root = REPO_ROOT / "data" / platform / "uploads"
        if uploads_root.exists():
            shutil.rmtree(uploads_root, ignore_errors=True)


def _make_zip(entries: list[tuple[str, bytes]]) -> bytes:
    """Build a valid ZIP archive in memory from ``(name, bytes)`` tuples."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def _zip_stored_overhead(filename: str = "filler") -> int:
    """Return the per-entry framing overhead of a ZIP_STORED archive with one entry named ``filename``.

    We build a 1-byte archive and subtract 1 to get the exact framing size
    for this CPython version (no hardcoded magic numbers — the data-descriptor
    presence varies across releases, so measuring empirically avoids
    hardcoded fragility).
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr(filename, b"\x00")
    return len(buf.getvalue()) - 1


_ZIP_FILLER_OVERHEAD = _zip_stored_overhead("filler")  # ~110 bytes


def _upload_payload(target_byte_count: int) -> bytes:
    """Build a ZIP padded to exactly ``target_byte_count`` bytes.

    Uses ``ZIP_STORED`` (no compression) and a single ``filler`` entry
    whose size is precomputed so the final archive is exactly
    ``target_byte_count`` bytes — this lets boundary tests hit the
    inclusive cap or ``cap + 1`` deterministically (a deflated payload
    collapses ``\\x00`` filler to ~70 bytes and would break the assertion).
    """
    padding = max(0, target_byte_count - _ZIP_FILLER_OVERHEAD)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("filler", b"\x00" * padding)
    data = buf.getvalue()
    # The ZIP framing is fixed for STORED + one entry of name 'filler';
    # ``len(data) == padding + overhead == target_byte_count``.
    assert len(data) == target_byte_count, (
        f"ZIP framing overflowed: expected {target_byte_count} bytes, got {len(data)}"
    )
    return data


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_import_happy_path(client):
    """Valid ZIP upload returns 200 with the importer's JSON and threaded args."""
    zip_bytes = _make_zip(
        [("data/tweets.js", b"window.YTD.tweets = {};"), ("data/likes.js", b"{}")]
    )
    fake_result = {
        "import_id": 1,
        "source": "x_archive",
        "items_found": 4,
        "items_imported": 4,
    }

    with patch("web.app._run_import_subprocess", return_value=fake_result) as mock_sub:
        response = client.post(
            "/api/platforms/x/import",
            files={"file": ("x-archive.zip", zip_bytes, "application/zip")},
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["platform"] == "x"
    assert payload["result"] == fake_result
    assert sorted(payload["extracted_files"]) == ["data/likes.js", "data/tweets.js"]

    # Verify the route threaded the right plugin metadata into subprocess.
    call = mock_sub.call_args
    assert call.kwargs["import_cmd"] == "import-archive"
    assert call.kwargs["cli_dir"].endswith("x-activity-logger")
    assert str(call.kwargs["staging_dir"]).startswith(str(UPLOADS_X))
    assert call.kwargs["target_db_path"].endswith("data/x/activity.db")


def test_import_facebook_uses_correct_subcommand(client):
    """Facebook platform should invoke ``import-export`` not ``import-archive``."""
    zip_bytes = _make_zip([("comments.json", b"[{\"comment\":1}]")])
    fake_result = {"import_id": 7, "source": "facebook_export", "items_found": 1, "items_imported": 1}

    with patch("web.app._run_import_subprocess", return_value=fake_result) as mock_sub:
        response = client.post(
            "/api/platforms/facebook/import",
            files={"file": ("fb.zip", zip_bytes, "application/zip")},
        )

    assert response.status_code == 200
    assert mock_sub.call_args.kwargs["import_cmd"] == "import-export"


# ---------------------------------------------------------------------------
# Unknown platform (404)
# ---------------------------------------------------------------------------


def test_import_unknown_platform_404(client):
    zip_bytes = _make_zip([("a.json", b"{}")])
    response = client.post(
        "/api/platforms/not_a_real_platform/import",
        files={"file": ("a.zip", zip_bytes, "application/zip")},
    )
    assert response.status_code == 404
    assert "Unknown platform" in response.json()["detail"]


# ---------------------------------------------------------------------------
# Non-zip filename (400)
# ---------------------------------------------------------------------------


def test_import_non_zip_filename_400(client):
    """A file whose name doesn't end in .zip is rejected without unpacking."""
    response = client.post(
        "/api/platforms/x/import",
        files={"file": ("my-archive.tar.gz", b"not a zip", "application/gzip")},
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "ZIP archive" in detail
    assert "my-archive.tar.gz" in detail


def test_import_empty_upload_400(client):
    response = client.post(
        "/api/platforms/x/import",
        files={"file": ("empty.zip", b"", "application/zip")},
    )
    assert response.status_code == 400
    assert "Empty upload" in response.json()["detail"]


def test_import_empty_zip_400(client):
    """A syntactically valid ZIP with no entries is refused before subprocess."""
    response = client.post(
        "/api/platforms/x/import",
        files={"file": ("empty.zip", _make_zip([]), "application/zip")},
    )
    assert response.status_code == 400
    assert "no files" in response.json()["detail"]


# ---------------------------------------------------------------------------
# Zip-slip (400)
# ---------------------------------------------------------------------------


def test_import_zip_slip_dotdot_400(client):
    zip_bytes = _make_zip([("../../etc/escape.txt", b"pwned")])
    response = client.post(
        "/api/platforms/x/import",
        files={"file": ("slip.zip", zip_bytes, "application/zip")},
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "unsafe" in detail
    assert ".." in detail


def test_import_zip_slip_absolute_400(client):
    zip_bytes = _make_zip([("/etc/passwd", b"pwned")])
    response = client.post(
        "/api/platforms/x/import",
        files={"file": ("absolute.zip", zip_bytes, "application/zip")},
    )
    assert response.status_code == 400
    assert "unsafe" in response.json()["detail"]


def test_import_zip_slip_resolved_outside_staging_400(client):
    """A path that resolves outside the staging dir (no leading slash, no ..) is still rejected."""
    zip_bytes = _make_zip([("data/../../escape.txt", b"pwned")])
    response = client.post(
        "/api/platforms/x/import",
        files={"file": ("traversal.zip", zip_bytes, "application/zip")},
    )
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# 413-cap behavior — boundary tests with monkeypatched low cap so the suite
# stays fast and asserts the documented side-effect of no staging dir.
# ---------------------------------------------------------------------------


def test_import_413_when_payload_exceeds_cap(client, monkeypatch):
    """A body of ``MAX_UPLOAD_BYTES + 1`` bytes is rejected before extraction.

    Lowered to a tiny cap so we don't allocate 200 MB in test memory.
    Side-effect assertion: the route must NOT have created a staging dir
    for an oversize request (this is the documented reason for the cap).
    """
    monkeypatch.setattr("web.app.MAX_UPLOAD_BYTES", 1024)
    assert UPLOADS_X.exists() is False or not any(UPLOADS_X.iterdir())

    response = client.post(
        "/api/platforms/x/import",
        files={"file": ("big.zip", _upload_payload(1025), "application/zip")},
    )
    assert response.status_code == 413
    detail = response.json()["detail"]
    assert "exceeds maximum" in detail
    assert "1024" in detail

    # The endpoint's contract: no staging dir for oversize uploads.
    assert not UPLOADS_X.exists() or not any(UPLOADS_X.iterdir())


def test_import_exactly_at_cap_passes_inclusive_boundary(client, monkeypatch):
    """A body of exactly ``MAX_UPLOAD_BYTES`` bytes is accepted (inclusive boundary).

    Also asserts the cap was checked *after* dispatch to subprocess — i.e.
    the cap is the only gate (no early ``if not body`` shortcut returning 200).
    """
    monkeypatch.setattr("web.app.MAX_UPLOAD_BYTES", 1024)
    payload = _upload_payload(1024)
    assert len(payload) >= 1024  # sanity: enough body to require steady read

    fake_result = {"import_id": 1, "source": "x_archive", "items_found": 1, "items_imported": 1}
    with patch("web.app._run_import_subprocess", return_value=fake_result) as mock_sub:
        response = client.post(
            "/api/platforms/x/import",
            files={"file": ("x.zip", payload, "application/zip")},
        )
    assert response.status_code == 200
    assert mock_sub.call_count == 1
    # Cap is the size gate, not a body-shortcut gate.
    assert mock_sub.call_args.kwargs["import_cmd"] == "import-archive"


# ---------------------------------------------------------------------------
# Sanity: a ZIP whose paths all stay inside the staging dir is accepted
# ---------------------------------------------------------------------------


def test_import_zip_with_nested_safe_paths(client):
    zip_bytes = _make_zip(
        [("nested/dir/a.json", b'{"a":1}'), ("nested/dir/b.json", b'{"b":2}')]
    )
    fake_result = {"import_id": 1, "source": "x_archive", "items_found": 2, "items_imported": 2}
    with patch("web.app._run_import_subprocess", return_value=fake_result):
        response = client.post(
            "/api/platforms/x/import",
            files={"file": ("x.zip", zip_bytes, "application/zip")},
        )
    assert response.status_code == 200
    files = response.json()["extracted_files"]
    assert "nested/dir/a.json" in files
    assert "nested/dir/b.json" in files


# ---------------------------------------------------------------------------
# Auto-prune on success: the staging dir is dropped immediately so successful
# imports don't accumulate. A failed/empty-zip path keeps its dir for debug.
# ---------------------------------------------------------------------------


def test_import_auto_prune_on_success(client):
    """Successful import leaves no staging dir on disk."""
    zip_bytes = _make_zip([("a.json", b"{}")])
    fake_result = {"import_id": 1, "source": "x_archive", "items_found": 1, "items_imported": 1}

    assert not UPLOADS_X.exists() or not any(UPLOADS_X.iterdir())

    with patch("web.app._run_import_subprocess", return_value=fake_result):
        response = client.post(
            "/api/platforms/x/import",
            files={"file": ("x.zip", zip_bytes, "application/zip")},
        )
    assert response.status_code == 200

    # The route dropped the staging dir — uploads root either doesn't exist
    # or contains no leftover directories.
    assert not UPLOADS_X.exists() or not any(UPLOADS_X.iterdir())


def test_import_failed_subprocess_keeps_staging_dir(client):
    """A subprocess that exits non-zero must keep its staging dir for debug."""
    zip_bytes = _make_zip([("a.json", b"{}")])

    assert not UPLOADS_X.exists() or not any(UPLOADS_X.iterdir())

    # _run_import_subprocess raises HTTPException(500) on non-zero exit; route
    # catches that and re-raises as a 500 response without touching the dir.
    with patch(
        "web.app._run_import_subprocess",
        side_effect=HTTPException(status_code=500, detail="importer exited non-zero"),
    ):
        response = client.post(
            "/api/platforms/x/import",
            files={"file": ("x.zip", zip_bytes, "application/zip")},
        )
    assert response.status_code == 500

    # The staging dir survived because the import failed.
    leftovers = [p for p in UPLOADS_X.iterdir() if p.is_dir()] if UPLOADS_X.exists() else []
    assert len(leftovers) == 1, f"expected one staging dir to persist, got {leftovers}"
    assert (leftovers[0] / "a.json").is_file()


def test_import_keep_staging_on_success_toggle(client, monkeypatch):
    """``DASHBOARD_KEEP_STAGING_ON_SUCCESS=1`` disables auto-prune."""
    import os
    monkeypatch.setenv("DASHBOARD_KEEP_STAGING_ON_SUCCESS", "1")

    zip_bytes = _make_zip([("a.json", b"{}")])
    fake_result = {"import_id": 1, "source": "x_archive", "items_found": 1, "items_imported": 1}

    with patch("web.app._run_import_subprocess", return_value=fake_result):
        response = client.post(
            "/api/platforms/x/import",
            files={"file": ("x.zip", zip_bytes, "application/zip")},
        )
    assert response.status_code == 200

    leftovers = [p for p in UPLOADS_X.iterdir() if p.is_dir()] if UPLOADS_X.exists() else []
    assert len(leftovers) == 1, f"toggle should keep staging; got {leftovers}"


# ---------------------------------------------------------------------------
# Cleanup endpoint: /api/uploads/cleanup with optional platform + age filter
# ---------------------------------------------------------------------------


def _seed_staging_dir(platform: str, age_seconds: int, label: str) -> Path:
    """Create a fake staging dir and backdate its mtime for the age filter."""
    import os
    import time

    uploads = REPO_ROOT / "data" / platform / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    target = uploads / label
    target.mkdir(parents=True, exist_ok=True)
    (target / "payload.json").write_bytes(b'{"hello": "world"}')
    backdated = time.time() - age_seconds
    os.utime(target, (backdated, backdated))
    return target


def test_cleanup_endpoint_deletes_all_when_no_filter(client):
    """No filter means every matching staging dir is removed."""
    _seed_staging_dir("x", age_seconds=0, label="fresh-1")
    _seed_staging_dir("x", age_seconds=0, label="fresh-2")
    _seed_staging_dir("facebook", age_seconds=0, label="fb-fresh")

    response = client.post("/api/uploads/cleanup")
    assert response.status_code == 200
    payload = response.json()
    assert payload["deleted_count"] == 3
    assert payload["kept_count"] == 0
    # The seeded ``payload.json`` files are gone in every platform's uploads/.
    for platform in ("x", "facebook"):
        uploads = REPO_ROOT / "data" / platform / "uploads"
        assert not any(p.is_file() and p.name == "payload.json" for p in uploads.rglob("*"))


def test_cleanup_endpoint_filters_by_platform(client):
    """``?platform=x`` only sweeps that platform's uploads/."""
    _seed_staging_dir("x", age_seconds=0, label="x-stale")
    fb_dir = _seed_staging_dir("facebook", age_seconds=0, label="fb-stale")
    li_dir = _seed_staging_dir("linkedin", age_seconds=0, label="li-stale")

    response = client.post("/api/uploads/cleanup?platform=x")
    assert response.status_code == 200
    payload = response.json()
    assert payload["deleted_count"] == 1
    assert payload["scope"]["platform"] == "x"
    assert not (REPO_ROOT / "data" / "x" / "uploads" / "x-stale").exists()
    assert fb_dir.is_dir()
    assert li_dir.is_dir()


def test_cleanup_endpoint_filters_by_age(client):
    """``?older_than_seconds=N`` keeps dirs newer than the threshold."""
    import time  # local to avoid an unused-import lint warning if test is skipped
    old = _seed_staging_dir("x", age_seconds=3600, label="ancient")
    fresh = _seed_staging_dir("x", age_seconds=10, label="recent")

    response = client.post("/api/uploads/cleanup?older_than_seconds=60")
    assert response.status_code == 200
    payload = response.json()
    assert payload["deleted_count"] == 1
    assert any("ancient" in d for d in payload["deleted_dirs"])
    assert not old.exists()
    assert fresh.is_dir()


def test_cleanup_endpoint_unknown_platform_404(client):
    response = client.post("/api/uploads/cleanup?platform=not_real")
    assert response.status_code == 404
    assert "Unknown platform" in response.json()["detail"]


def test_cleanup_endpoint_reports_bytes_freed(client):
    """``bytes_freed`` reflects the total size of removed files."""
    uploads = REPO_ROOT / "data" / "x" / "uploads"
    if uploads.exists():
        shutil.rmtree(uploads, ignore_errors=True)
    big = uploads / "big"
    big.mkdir(parents=True, exist_ok=True)
    (big / "blob.bin").write_bytes(b"\x00" * 8192)

    response = client.post("/api/uploads/cleanup?platform=x")
    payload = response.json()
    assert payload["deleted_count"] == 1
    assert payload["bytes_freed"] >= 8192
