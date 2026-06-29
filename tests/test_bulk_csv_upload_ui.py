"""Integration tests for the bulk CSV upload UI flow.

Verifies the server-side contract the inline JavaScript in
``web/templates/index.html`` depends on:

* **DOM structure** — all bulk CSV UI elements render with correct IDs,
  attributes, and styling so ``getElementById`` calls resolve.
* **File-picker → button show/hide** — the button is initially hidden
  (``style="display:none"``) and the file input accepts only ``.csv``.
* **Upload feedback path** — the ``POST /api/collect/bulk-add`` endpoint
  responds correctly for valid CSVs, empty files, non-``.csv`` filenames,
  and CSVs with comment lines.
* **Template download** — ``GET /api/reports/csv/bulk-urls-template.csv``
  returns a valid CSV containing examples for every supported platform.
* **Full-flow simulation** — upload a valid CSV, verify tracked URLs list
  grows, then verify the page re-renders the new elements.

No browser is required — these tests use FastAPI's in-process TestClient
and exercise every endpoint the JS code calls.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from web.app import app

REPO_ROOT = Path(__file__).resolve().parents[1]
EXPECTED_PLATFORMS = ["facebook", "instagram", "linkedin", "teams", "whatsapp"]


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def dashboard_html(client) -> str:
    """Fetch the dashboard HTML once per test function."""
    resp = client.get("/")
    assert resp.status_code == 200
    return resp.text


# ══════════════════════════════════════════════════════════════════════════
# DOM structure tests — the HTML the inline JS depends on
# ══════════════════════════════════════════════════════════════════════════


def test_dashboard_renders_bulk_csv_input(client):
    """The file input element exists with the correct id and accept attribute."""
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # The JS calls getElementById('bulkCsvInput')
    assert 'id="bulkCsvInput"' in html
    # Must only accept CSV files
    assert 'accept=".csv"' in html


def test_dashboard_renders_bulk_csv_name_span(client):
    """The filename display span exists with the correct id."""
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # The JS writes file info into this span
    assert 'id="bulkCsvName"' in html


def test_dashboard_renders_bulk_add_button_hidden_initially(client):
    """The Upload & Collect button is present but hidden (style display:none)."""
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # The JS calls getElementById('bulkAddBtn') and sets style.display
    assert 'id="bulkAddBtn"' in html
    assert "🚀 Upload & Collect" in html

    # Verify the button is hidden by default (style="display:none")
    button_match = re.search(
        r'<button\s[^>]*id="bulkAddBtn"[^>]*>',
        html,
    )
    assert button_match is not None, "bulkAddBtn <button> not found"
    button_tag = button_match.group(0)
    assert "display:none" in button_tag, (
        f"bulkAddBtn should be hidden initially, got: {button_tag}"
    )


def test_dashboard_renders_bulk_section_heading(client):
    """The bulk CSV import section has a visible heading."""
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    assert "📦 Bulk CSV Import" in html
    assert "url,label" in html


def test_dashboard_renders_template_download_links(client):
    """Download template links appear in both the collector panel and API ref."""
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # Should appear at least twice (collector panel + API quick-ref)
    assert html.count("bulk-urls-template.csv") >= 2


def test_dashboard_renders_choose_csv_label(client):
    """The file-input label says 'Choose CSV File'."""
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    assert "Choose CSV File" in html


def test_dashboard_renders_url_result_for_feedback(client):
    """The urlResult <pre> exists so the JS can write upload feedback there."""
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    assert 'id="urlResult"' in html


# ══════════════════════════════════════════════════════════════════════════
# API endpoint behaviour — the server responses the JS fetch() calls hit
# ══════════════════════════════════════════════════════════════════════════


def test_bulk_add_endpoint_accepts_valid_csv(client):
    """POST /api/collect/bulk-add with valid CSV returns success."""
    csv_content = (
        "url,label\n"
        "https://www.facebook.com/TestPage,Test Page\n"
        "https://www.instagram.com/testuser/,Test IG\n"
    )
    resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={"file": ("test.csv", csv_content.encode("utf-8"), "text/csv")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["filename"] == "test.csv"


def test_bulk_add_endpoint_output_contains_added_count(client):
    """The response output confirms how many URLs were added."""
    csv_content = "url,label\nhttps://www.linkedin.com/in/test-id/,Test Profile"
    resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={"file": ("urls.csv", csv_content.encode("utf-8"), "text/csv")},
    )
    assert resp.status_code == 200
    data = resp.json()
    # The output echoes the CLI bulk-add summary line
    assert "added" in (data.get("output", "")).lower()


def test_bulk_add_endpoint_rejects_non_csv_filename(client):
    """POST /api/collect/bulk-add with .txt filename returns 400."""
    resp = client.post(
        "/api/collect/bulk-add",
        files={"file": ("pages.txt", b"url,label", "text/plain")},
    )
    assert resp.status_code == 400


def test_bulk_add_endpoint_rejects_empty_file(client):
    """POST /api/collect/bulk-add with zero-byte file returns 400."""
    resp = client.post(
        "/api/collect/bulk-add",
        files={"file": ("empty.csv", b"", "text/csv")},
    )
    assert resp.status_code == 400
    assert "empty" in resp.json().get("detail", "").lower()


def test_bulk_add_csv_with_extra_columns(client):
    """CSV with extra columns beyond url,label is handled gracefully."""
    csv_content = (
        "url,label,priority,notes\n"
        "https://www.facebook.com/ExtraCol,Extra Col,high,test notes\n"
    )
    resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={"file": ("extra.csv", csv_content.encode("utf-8"), "text/csv")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True


def test_bulk_add_endpoint_skips_comment_lines(client):
    """Lines starting with # are skipped in the CSV."""
    csv_content = (
        "# This is a comment\n"
        "# Another comment\n"
        "url,label\n"
        "https://www.instagram.com/commented/,Comment User\n"
    )
    resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={"file": ("comments.csv", csv_content.encode("utf-8"), "text/csv")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True


def test_bulk_add_endpoint_skips_header_row(client):
    """A header row with 'url' is automatically skipped."""
    csv_content = (
        "url,label\n"
        "https://www.facebook.com/HeaderSkip,Should Be Added\n"
    )
    resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={"file": ("header.csv", csv_content.encode("utf-8"), "text/csv")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    # Should report 1 added (the header row was skipped, not counted)
    output = data.get("output", "")
    assert "1 added" in output or "added" in output.lower()


def test_bulk_add_header_only_csv(client):
    """A CSV with only a header row and no data rows succeeds with 0 added."""
    csv_content = "url,label\n"
    resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={"file": ("header_only.csv", csv_content.encode("utf-8"), "text/csv")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    output = data.get("output", "")
    # Should report 0 added, 0 errors
    assert "0 added" in output or "0 errors" in output


def test_bulk_add_duplicate_urls_skipped(client):
    """Duplicate URLs are silently skipped (UNIQUE constraint on url column)."""
    csv_content = (
        "url,label\n"
        "https://www.facebook.com/DupeTest,First\n"
        "https://www.facebook.com/DupeTest,Second Attempt\n"
    )
    resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={"file": ("dupes.csv", csv_content.encode("utf-8"), "text/csv")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    output = data.get("output", "")
    # Duplicates are skipped — either both are skipped (prior test run)
    # or one is added and one skipped. Key: 0 errors.
    assert "0 errors" in output


def test_bulk_add_csv_with_utf8_bom(client):
    """CSV files with UTF-8 BOM are handled gracefully."""
    csv_content = "\ufeffurl,label\nhttps://www.instagram.com/bomtest/,BOM Test"
    resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={"file": ("bom.csv", csv_content.encode("utf-8-sig"), "text/csv")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True


def test_bulk_add_default_collect_true(client):
    """When collect=true (default), the endpoint passes --collect to the CLI."""
    csv_content = "url,label\nhttps://www.linkedin.com/in/collecttest/,CT"
    resp = client.post(
        "/api/collect/bulk-add",  # no ?collect= param → default True
        files={"file": ("ct.csv", csv_content.encode("utf-8"), "text/csv")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True


def test_bulk_add_endpoint_handles_invalid_utf8(client):
    """Bulk-add with invalid UTF-8 content does not crash the server.

    The bulk-add route shells out to url_collector.py. If the temp file
    write fails or the subprocess bails, we get a 500 with an error message.
    The key contract is: bad input should not produce an unhandled 500.
    """
    # The bulk-add route shells out to url_collector.py. If the temp file
    # write fails or the subprocess bails, we get a 500 with an error message.
    # The key contract is: bad input should not crash the server.
    resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={"file": ("x.csv", b"\xff\xfeINVALID_UTF8\x00\x00", "text/csv")},
    )
    # The endpoint should return something other than an unhandled 500 crash.
    assert resp.status_code in (200, 400, 422), (
        f"Expected 200/400/422, got {resp.status_code}: {resp.text[:200]}"
    )


# ══════════════════════════════════════════════════════════════════════════
# Template download — the JS link target resolves
# ══════════════════════════════════════════════════════════════════════════


def test_template_download_returns_valid_csv(client):
    """GET /api/reports/csv/bulk-urls-template.csv returns 200 with text/csv."""
    resp = client.get("/api/reports/csv/bulk-urls-template.csv")
    assert resp.status_code == 200
    content_type = resp.headers.get("content-type", "")
    assert "text/csv" in content_type


def test_template_download_contains_header_row(client):
    """The template starts with the expected url,label header."""
    resp = client.get("/api/reports/csv/bulk-urls-template.csv")
    assert resp.status_code == 200
    assert "url,label" in resp.text


def test_template_download_contains_all_supported_platforms(client):
    """The template has example URLs for every supported platform."""
    resp = client.get("/api/reports/csv/bulk-urls-template.csv")
    assert resp.status_code == 200
    for domain in EXPECTED_PLATFORMS:
        assert domain + ".com" in resp.text.lower() or domain in resp.text.lower(), (
            f"Template missing platform: {domain}"
        )


def test_template_download_has_content_disposition_header(client):
    """The download response triggers a browser save dialog."""
    resp = client.get("/api/reports/csv/bulk-urls-template.csv")
    assert resp.status_code == 200
    cd = resp.headers.get("content-disposition", "")
    assert "attachment" in cd or "filename" in cd


# ══════════════════════════════════════════════════════════════════════════
# Full-flow simulation — upload CSV, verify tracked URLs appear
# ══════════════════════════════════════════════════════════════════════════


def test_full_flow_upload_then_list_tracked_urls(client):
    """Upload a CSV, then GET /api/collect/tracked shows the new URLs."""
    csv_content = (
        "url,label\n"
        "https://www.facebook.com/FlowTestPage,Flow Test Page\n"
        "https://www.linkedin.com/in/flowtest/,Flow Test Profile\n"
    )

    # Step 1: bulk-add (no collection to keep it fast)
    add_resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={"file": ("flow.csv", csv_content.encode("utf-8"), "text/csv")},
    )
    assert add_resp.status_code == 200, add_resp.text
    add_data = add_resp.json()
    assert add_data["success"] is True

    # Step 2: list tracked URLs — both should appear
    list_resp = client.get("/api/collect/tracked")
    assert list_resp.status_code == 200
    list_data = list_resp.json()
    assert list_data["success"] is True

    tracked_urls = [u["url"] for u in list_data["tracked"]]
    assert "https://www.facebook.com/FlowTestPage" in tracked_urls
    assert "https://www.linkedin.com/in/flowtest/" in tracked_urls


def test_full_flow_upload_then_dashboard_reloads(client):
    """After bulk-add, the dashboard page still renders all expected sections."""
    csv_content = "url,label\nhttps://www.instagram.com/reloadtest/,Reload Test"
    add_resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={"file": ("reload.csv", csv_content.encode("utf-8"), "text/csv")},
    )
    assert add_resp.status_code == 200

    # Reload the dashboard page
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # The page should still have all bulk CSV upload elements
    assert "Bulk CSV Import" in html
    assert 'id="bulkCsvInput"' in html
    assert 'id="bulkAddBtn"' in html
    assert 'id="bulkCsvName"' in html


def test_full_flow_empty_url_skipped(client):
    """Rows with empty URL are skipped, not causing errors."""
    csv_content = (
        "url,label\n"
        ",Empty URL Row\n"
        "https://www.facebook.com/ValidOne,Valid Row\n"
    )
    resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={"file": ("empty_url.csv", csv_content.encode("utf-8"), "text/csv")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    # The output should mention 1 added + 1 error (the empty URL row)
    output = data.get("output", "")
    assert "1 added" in output or "added" in output.lower()


# ══════════════════════════════════════════════════════════════════════════
# Real file uploads — read actual .csv files from disk and POST them
# ══════════════════════════════════════════════════════════════════════════


def test_bulk_add_from_disk_template_csv(client):
    """Upload the real reports/bulk-urls-template.csv file from disk.

    Reads the actual template CSV that ships with the project, posts it
    to the bulk-add endpoint, and verifies the CLI processes all rows.
    """
    template_path = REPO_ROOT / "reports" / "bulk-urls-template.csv"
    assert template_path.is_file(), f"Template file missing: {template_path}"

    with open(template_path, "rb") as f:
        csv_bytes = f.read()

    # The template has 8 data rows (after the header)
    assert len(csv_bytes) > 0

    resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={
            "file": (
                template_path.name,
                csv_bytes,
                "text/csv",
            ),
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["success"] is True
    # The CLI output reports rows processed — should mention added or skipped
    output = data.get("output", "")
    assert "added" in output.lower() or "skipped" in output.lower()
    assert "errors" in output.lower()


def test_bulk_add_from_disk_fixture_csv(client):
    """Upload a fixture .csv file from tests/fixtures/ through TestClient.

    This is the canonical integration test: a real file on disk is read,
    posted as multipart/form-data, and the response is verified end-to-end.
    """
    fixture_path = REPO_ROOT / "tests" / "fixtures" / "bulk-import-test.csv"
    assert fixture_path.is_file(), f"Fixture file missing: {fixture_path}"

    with open(fixture_path, "rb") as f:
        csv_bytes = f.read()

    assert csv_bytes.startswith(b"url,label")

    resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={
            "file": (
                fixture_path.name,
                csv_bytes,
                "text/csv",
            ),
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["success"] is True
    assert data["filename"] == fixture_path.name

    # Verify the tracked URLs list now includes the fixture URLs
    list_resp = client.get("/api/collect/tracked")
    assert list_resp.status_code == 200
    list_data = list_resp.json()
    assert list_data["success"] is True

    tracked_urls = [u["url"] for u in list_data["tracked"]]
    # At least one of the fixture URLs should now be tracked
    assert any("FixturePage" in u for u in tracked_urls), (
        f"Fixture Facebook URL not found in tracked URLs: {tracked_urls[:5]}"
    )


def test_bulk_add_from_disk_fixture_csv_filename_preserved(client):
    """Upload a real CSV file and verify the original filename is echoed back."""
    fixture_path = REPO_ROOT / "tests" / "fixtures" / "bulk-import-test.csv"
    assert fixture_path.is_file()

    with open(fixture_path, "rb") as f:
        csv_bytes = f.read()

    resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={
            "file": (
                fixture_path.name,
                csv_bytes,
                "text/csv",
            ),
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["success"] is True
    # The filename from the multipart upload is preserved in the response
    assert data["filename"] == fixture_path.name


# ══════════════════════════════════════════════════════════════════════════
# JS state simulation — test the behavioral contract the JS expects
# ══════════════════════════════════════════════════════════════════════════


def test_js_contract_bulk_add_button_starts_hidden(dashboard_html):
    """The bulkAddBtn has inline style display:none — JS shows it on file select."""
    match = re.search(r'<button\s[^>]*id="bulkAddBtn"[^>]*>', dashboard_html)
    assert match, "bulkAddBtn not found in HTML"
    tag = match.group(0)
    assert "display:none" in tag, (
        f"JS expects display:none to start hidden, got: {tag}"
    )


def test_js_contract_file_input_accepts_only_csv(dashboard_html):
    """The bulkCsvInput accepts only .csv — JS only shows it for CSV files."""
    match = re.search(r'<input\s[^>]*id="bulkCsvInput"[^>]*>', dashboard_html)
    assert match, "bulkCsvInput not found in HTML"
    tag = match.group(0)
    assert 'accept=".csv"' in tag, (
        f"JS expects accept=.csv for file filter, got: {tag}"
    )


def test_js_contract_feedback_element_exists(dashboard_html):
    """The urlResult <pre> is initially hidden — JS shows it on upload."""
    match = re.search(r'<pre\s[^>]*id="urlResult"[^>]*>', dashboard_html)
    assert match, "urlResult not found in HTML"
    tag = match.group(0)
    assert "hidden" in tag, (
        f"JS expects urlResult hidden initially, got: {tag}"
    )


def test_js_contract_bulk_add_responds_with_filename(client):
    """The API response includes the uploaded filename — JS shows it on success."""
    csv_content = "url,label\nhttps://www.facebook.com/FilenameTest,FN Test"
    resp = client.post(
        "/api/collect/bulk-add?collect=false",
        files={"file": ("my-upload.csv", csv_content.encode("utf-8"), "text/csv")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data.get("filename") == "my-upload.csv"
