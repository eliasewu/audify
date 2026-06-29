# Audify · Web Dashboard

This is the contributor-facing reference for `web/` — the local FastAPI
dashboard that browses and (optionally) drives ingestion for the SQLite
databases produced by the per-platform CLI tools
(`facebook-activity-logger/`, `x-activity-logger/`, `linkedin-activity-logger/`).

If you want to **use** the dashboard, the [Quick start](#quick-start) section is
all you need. If you want to **change** it — add routes, expand the UI,
touch the upload bridge — read the whole thing. The [Architecture](#architecture)
section is the one to keep in your head while editing.

## What `web/` is (and isn't)

- **Is**: a read-only browse surface for `data/<platform>/activity.db`,
  plus one optional ingestion bridge (`POST /api/platforms/{name}/import`)
  and one housekeeping endpoint (`POST /api/uploads/cleanup`).
- **Is not**: an alternative implementation of parsers, importers, or
  schema validation. Ingestion still lives in the per-platform CLIs;
  the dashboard's import route is a thin subprocess wrapper around them.
- **Is not**: a public service. It binds `0.0.0.0:7171` and is unauthenticated
  by default. Gate it with `DASHBOARD_TOKEN` / `DASHBOARD_USERNAME` + `DASHBOARD_PASSWORD`
  (see [Auth gating](#auth-gating)) or front it with a reverse proxy
  before exposing it beyond localhost.

## Repository layout

```
web/
├── README.md          ← you are here
├── __init__.py        ← makes `web/` importable (`python -m web.app`)
├── app.py             ← FastAPI routes, helpers, auth, import bridge
├── seed.py            ← `python -m web.seed` populates `data/<platform>/activity.db`
│                        with the bundled fixtures (one command, no argv);
│                        safe to re-run
├── start.sh           ← launcher (foreground, --background, --stop)
├── templates/
│   └── index.html     ← single-page dashboard (Jinja2 + inline JS for uploads)
├── static/
│   └── styles.css     ← dark-theme tokens + per-badge classes
└── uvicorn.pid        ← pidfile when started with `--background`
    uvicorn.log        ← stdout/stderr from uvicorn (gitignored)
```

The dashboard talks to the per-platform CLIs **only** through their `src.main`
CLI (`import-archive` / `import-export`). It never imports platform-internal
modules — the only cross-package import is from `profile_activity_core`,
which owns the `Activity` dataclass, the `Database` SQLite wrapper, and the
shared analytics helpers.

## Architecture

```
    Browser  ─────►  FastAPI route  ─────►  profile_activity_core.Database  ──►  data/<platform>/activity.db
                       │   ▲
                       │   │  (read-only browse APIs)
                       │
                       └── POST /api/platforms/{name}/import  ─► subprocess ─► per-platform CLI
                            (the only route that talks to per-platform modules)

                       POST /api/uploads/cleanup  ─► walk data/<platform>/uploads/<uuid>/  ─► rmtree
                            (operates only on the staging dir tree; no DB calls, no CLI calls)
```

The import bridge is the part that needs the most care when you extend the
dashboard. The contract is:

1. `POST /api/platforms/{name}/import` validates the upload is a ZIP, rejects
   zip-slip entries, and extracts into `data/<platform>/uploads/<uuid>/`.
2. It then runs `python3 -m src.main <import_cmd> --path <staging_dir>` from
   the platform's CLI directory (`cli_dir` in `PLATFORMS`), with
   `DATABASE_PATH` pointed at the dashboard's `data/<platform>/activity.db`.
3. The CLI's JSON output is returned to the browser verbatim.
4. On success, the staging directory is auto-pruned
   (`shutil.rmtree(staging_dir, ignore_errors=True)`). Set
   `DASHBOARD_KEEP_STAGING_ON_SUCCESS=1` to keep it for re-import / debugging.

What that means for contributors:

- **Don't reimplement parsers in `web/`.** If a new field is needed in
  `Activity`, add it in `profile_activity_core` and the importer; the
  dashboard just reads the column.
- **Don't import per-platform modules.** Use the CLI subprocess so schema
  validation and redaction stay where the platform owners can audit them.
- **Failure modes** the route already handles and you should preserve:
  - `400` — not a `.zip`, empty body, empty ZIP, zip-slip entry
  - `404` — unknown platform (`PLATFORMS.get(name)` miss)
  - `413` — body larger than `MAX_UPLOAD_BYTES` (200 MB)
  - `500` — importer exited non-zero, importer stdout was not valid JSON
  - `504` — importer exceeded `IMPORT_TIMEOUT_SECONDS` (300 s)

If you need a new platform, add it once in `PLATFORMS` (in `app.py`) — the
dashboard, the upload form, the imports table, and the
`/api/uploads/cleanup` filter all pick it up automatically.

## Quick start

```bash
# One-time, from the repo root:
pip install -e .
pip install --user --break-system-packages fastapi uvicorn python-multipart jinja2 httpx pytest

# 1. Seed sample data so the dashboard has something to show
python3 -m web.seed

# 2. Start the dashboard on port 7171
./web/start.sh --background

# 3. Visit http://localhost:7171
```

`start.sh` accepts three modes (see `web/start.sh` for the source):

| Command                         | Behavior                                                  |
| ------------------------------- | --------------------------------------------------------- |
| `./web/start.sh`                | Foreground uvicorn; Ctrl+C to stop.                       |
| `./web/start.sh --background`   | Background; writes pid to `web/uvicorn.pid`, logs to `web/uvicorn.log`. Auto-stops any prior instance. |
| `./web/start.sh --stop`         | Stops the background instance (SIGTERM, escalates to SIGKILL after 5 s). |

The script honors `PORT` and `HOST` env vars (defaults `7171` / `0.0.0.0`).
On Debian-style boxes without `python3-venv`, it appends the user's
`site.getusersitepackages()` to `PYTHONPATH` automatically so the
`pip install --user` packages are visible.

## Routes

| Method | Path                              | Notes                                                                                  |
| ------ | --------------------------------- | -------------------------------------------------------------------------------------- |
| GET    | `/`                               | Single-page dashboard (Jinja2 + a small inline JS upload helper).                      |
| GET    | `/api/health`                     | Liveness probe. Always returns `200 {"status":"ok"}` when uvicorn is up.              |
| GET    | `/api/platforms`                  | All platforms + their DB status (`initialized`, `size_bytes`, `db_path`).               |
| GET    | `/api/platforms/{name}/summary`   | Counts by activity type + raw-item count for one platform.                              |
| GET    | `/api/activities`                 | Filtered activity list. Query params: `source` (x/facebook/linkedin), `type` (normalized), `limit` (1..1000), `offset` (0..10000). Reads each platform's DB with a SQL-pushed `WHERE source = ? AND activity_type = ? LIMIT ? OFFSET ?`. |
| GET    | `/api/activities/{activity_id}`   | Single activity detail; iterates platforms until the id is found (404 otherwise).       |
| GET    | `/api/summary`                    | Aggregate counts across every platform (totals + per-platform breakdown).               |
| GET    | `/api/imports`                    | Most recent `imports` table rows across every platform; last 30 (20 per platform).      |
| POST   | `/api/platforms/{name}/import`   | Multipart upload (field `file`). See [Importing via the dashboard](#importing-via-the-dashboard). |
| POST   | `/api/uploads/cleanup`            | Sweep staging dirs. Optional `platform` (404 on unknown); optional `older_than_seconds` (ge=0). Returns `{deleted_count, kept_count, bytes_freed, deleted_dirs, kept_dirs, scope}`.            |
| POST   | `/api/collect/bulk-add`           | Upload a CSV file (`url,label` columns) to bulk-track page/group URLs and optionally collect. Accepts `collect=true` (default). Max 10 MB. Response echoes the CLI `bulk-add` output. |

`/api/activities` is the only SQL-pushed route — every read boundary stays
inside `Database.iter_activities(source, activity_type, limit, offset)` so
the dashboard scales with the underlying SQLite, not with row size.

## Importing via the dashboard

> Ingestion should happen via the per-platform CLIs. The endpoint below is a
> convenience for users who already have an archive downloaded and want to
> trigger ingestion without leaving the browser; it is a thin subprocess
> wrapper, not a re-implementation.

```bash
# Build a ZIP from the platform's archive directory first, then:
curl -X POST \
  -F "file=@./x-archive.zip" \
  http://localhost:7171/api/platforms/x/import
# → 200 {"platform":"x","staging_dir":"...","extracted_files":[...],"result":{...}}
```

The implementation enforces, in order:

- Filename ends in `.zip`.
- Body size ≤ `MAX_UPLOAD_BYTES` (200 MB; one byte over → 413).
- ZIP is parseable and contains at least one entry.
- Every entry passes the zip-slip guard (`name` does not start with `/` and
  does not contain `..`; resolved path stays under the staging dir).
- The subprocess returns within `IMPORT_TIMEOUT_SECONDS` (300 s) and prints
  valid JSON to stdout.

Set `DASHBOARD_KEEP_STAGING_ON_SUCCESS=1` to **disable** the post-success
`rmtree` so the extracted archive stays at `data/<platform>/uploads/<uuid>/`
for re-import. Stale staging dirs (failed imports, killed subprocesses) can
be reaped at any time:

```bash
# All platforms, every staging dir if older than a week
curl -X POST 'http://localhost:7171/api/uploads/cleanup?older_than_seconds=604800'

# Only the x platform's uploads/, regardless of age
curl -X POST 'http://localhost:7171/api/uploads/cleanup?platform=x'
```

The first successful import after the dashboard starts up will auto-prune
its staging dir under default settings, so accumulation is bounded in the
happy path; the manual endpoint covers failures / debug opt-ins.

### Bulk-adding URLs via the dashboard

The dashboard includes a URL Page & Group Collector panel that accepts
single URLs and bulk CSV uploads. Use the CLI directly or upload a CSV
through the API:

```bash
# Bulk-add from a CSV file (url,label columns) — auto-collects by default
curl -X POST \
  -F "file=@./my-pages.csv" \
  "http://localhost:7171/api/collect/bulk-add?collect=true"
# → 200 {"success":true,"output":"...","filename":"my-pages.csv"}
```

A downloadable CSV template with examples for every supported platform is
available at `GET /api/reports/csv/bulk-urls-template.csv`. CSV format:

```csv
url,label
https://www.facebook.com/YourPage,Your Facebook Page
https://www.instagram.com/your_username/,Your Instagram Profile
https://www.linkedin.com/company/your-company/,Your LinkedIn Company Page
https://www.linkedin.com/groups/123456/,Your LinkedIn Group
https://www.linkedin.com/in/your-profile-id/,Your LinkedIn Profile
https://teams.microsoft.com/l/team/19:abc123@thread.tacv2/conversations?groupId=abc123,Your Teams Group
https://chat.whatsapp.com/AbCdEfGhIjKlMnOp,Your WhatsApp Group
```

Behind the scenes, the endpoint shells out to `python url_collector.py bulk-add`
which classifies each URL by platform, stores it in `data/urls.db`, and
optionally runs the scraper. Collected posts land in `data/urls.db` and can
be exported via the dashboard's Markdown, PDF, CSV, and leads-download links.

## Auth gating

All routes — including `/`, `POST /api/platforms/{name}/import`, and
`POST /api/uploads/cleanup` — go through the same `Depends(require_auth)`
gate attached to `FastAPI(...)`. Auth is configured from env vars at
module load (no hot-reload if you change it — restart the dashboard).

| Env vars                                              | Scheme       | Browser UX                                    |
| ----------------------------------------------------- | ------------ | --------------------------------------------- |
| (none)                                                | Open         | Anyone reachable on the network.               |
| `DASHBOARD_TOKEN=<secret>`                            | Bearer       | Local-only; curl-friendly.                     |
| `DASHBOARD_USERNAME=<u>` + `DASHBOARD_PASSWORD=<p>`  | HTTP Basic   | Native browser prompt (Chrome saves it). Save the data via `curl -u u:p`.|

On a 401 the response includes `WWW-Authenticate: <scheme> realm="Dashboard"`,
which triggers the browser's built-in prompt. Tokens and passwords are
compared with `secrets.compare_digest` (constant-time) on every request.

## Data layout

```
data/
├── facebook/
│   ├── activity.db          ← SQLite, populated by facebook-activity-logger
│   └── uploads/<uuid>/      ← per-import staging (auto-pruned on success)
├── x/
│   ├── activity.db
│   └── uploads/<uuid>/
└── linkedin/
    ├── activity.db
    └── uploads/<uuid>/
```

`iter_activities` reads across all three DBs via SQL-pushed `WHERE source = ?`,
then merges and slices in Python so the cross-platform sort stays stable
by `(created_at DESC, id ASC)`. `source` values the importer writes:

| Platform  | `source` column value       |
| --------- | --------------------------- |
| facebook  | `facebook_export`           |
| x         | `x_archive`                 |
| linkedin  | `linkedin_archive`          |

The dashboard maps these to its own nicknames (`facebook` / `x` / `linkedin`)
via `SOURCE_LABELS` so URL filters stay short. The reverse map
(`SOURCE_TO_PLATFORM`) decorates the imports table view.

## Testing

Tests live in `tests/` at the repo root and use FastAPI's in-process
`TestClient` — no real uvicorn is spawned.

```bash
# from the repo root
python3 -m pytest -q                       # all tests
python3 -m pytest -q tests/test_web_…      # just the dashboard tests
```

The canonical patterns are:

- `tests/test_web_import_endpoint.py` — happy path, zip-slip, non-zip filename,
  413 cap (with `monkeypatch.setattr("web.app.MAX_UPLOAD_BYTES", ...)` so
  the boundary is exercised without allocating 200 MB), auto-prune, the
  `DASHBOARD_KEEP_STAGING_ON_SUCCESS` toggle, and the `/api/uploads/cleanup`
  endpoint (no filter, platform filter, age filter, unknown-platform 404,
  `bytes_freed` accounting).
- `tests/test_core_database.py` — the shared SQLite layer; add new tests
  here when you change `profile_activity_core/Database`.

Bug fixes ship with a test that reproduces the original failure.
Refactors that change behavior ship with a test that pins the new behavior.
A feature ships with a happy-path test and at least one negative case.

## Limitations / known gaps

- The auth gate is intentional but **not** a substitute for TLS. Always
  front non-localhost deployments with a reverse proxy that terminates
  TLS.
- The dashboard reads every DB sequentially on each `/api/activities`
  request. With three platforms × tens of thousands of rows this is still
  sub-second; if a single platform grows past ~1 M rows you'll want a
  background cache or per-platform pre-sorted indexes beyond `created_at`.
- `web/seed.py` is the only generator of sample data the dashboard
  exercises; production archives never go through it. Adding a new field
  to `Activity` requires updating `seed.py` fixtures if you want the
  dashboard to demonstrate it.
- The dashboard does not currently expose a per-import row status of its
  own; status is read from each platform's `imports` table. There is no
  cross-platform error-aggregation view beyond what `GET /api/imports`
  already returns.
- For non-localhost exposure, the dashboard itself only authenticates and
  rate-limits at the HTTP layer. A reference **nginx** config that terminates
  TLS, applies per-IP rate-limits at the edge, and binds the dashboard's
  loopback listener lives in [`proxy/`](proxy/) — see
  [`proxy/README.md`](proxy/README.md) for the operational
  checklist (cert acquisition, host binding, firewall posture).

## Contributing

PR / commit / test conventions live one level up at
[`../CONTRIBUTING.md`](../CONTRIBUTING.md). The README-link table there
points contributors at this file first when working in `web/`.
