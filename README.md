# Audify

Local-first social profile activity ingestion and reporting tools for Facebook, X, and LinkedIn.

This repository collects user-owned account export data and permitted official API data, normalizes it into a shared activity schema, stores it in local SQLite databases, and produces local JSON, CSV, and Markdown outputs.

## Contents

- [What This Project Does](#what-this-project-does)
- [Privacy And Compliance](#privacy-and-compliance)
- [Repository Layout](#repository-layout)
- [Supported Platforms](#supported-platforms)
- [Setup](#setup)
- [Quick start (dashboard)](#quick-start-dashboard)
- [Platform CLI Usage](#platform-cli-usage)
- [Development](#development)
- [Testing](#testing)
- [Contributing](#contributing)
- [Spec-Driven Workflow](#spec-driven-workflow)
- [Roadmap And Changelog](#roadmap-and-changelog)
- [Current Limitations](#current-limitations)

## What This Project Does

- Imports user-owned social account archives.
- Optionally imports from official platform APIs when valid permissions are configured.
- Normalizes records into a common `Activity` shape.
- Stores normalized records, import runs, profile records, and raw source items in SQLite.
- Preserves raw item provenance for auditability.
- Deduplicates raw source items with stable hashes.
- Exports normalized activity to JSON and CSV.
- Generates Markdown summary reports.
- Provides fixture-driven tests for representative archive shapes.
- Scrapes publicly visible posts from Facebook Pages/Groups, Instagram pages,
  LinkedIn Pages/Profiles/Groups, Microsoft Teams groups, and WhatsApp groups
  via URL tracking and bulk CSV import (`url_collector.py`).

> **Optional Local UI** in [`web/`](web/), port 7171. Run **`make web`** for one-shot onboarding, or see [Quick start (dashboard)](#quick-start-dashboard) below.

## What This Project Does Not Do

- It does not scrape private third-party data.
- It does not bypass authentication, privacy controls, access restrictions, rate limits, bot detection, or platform protections.
- It does not automate posting, growth workflows, surveillance, data resale, or unauthorized sharing.
- It does not require cloud services for core ingestion, storage, or reporting.
- It does not commit or ship personal data.

## Privacy And Compliance

This project may process sensitive personal data. Keep imports, local databases, exports, reports, and credentials private.

Rules for safe use:

- Ingest only data you are authorized to access and process.
- Prefer account archive imports as the baseline source.
- Use official APIs only with valid permissions and platform-compliant scopes.
- Store API credentials only in local environment variables.
- Never commit `.env` files, platform exports, SQLite databases, generated reports containing personal data, or access tokens.
- Review generated exports before sharing them.

The root `.gitignore` and platform `.gitignore` files exclude common local data and credential paths, but the user is still responsible for safe handling.

## Repository Layout

```text
audify/
  profile_activity_core/          Shared models, database, validation, analytics, reports
  facebook-activity-logger/       Facebook-specific CLI, parsers, importers, tests
  x-activity-logger/              X-specific CLI, parsers, importers, tests
  linkedin-activity-logger/       LinkedIn-specific CLI, parsers, importers, tests
  web/                            Local UI: FastAPI dashboard on port 7171 (see web/README.md)
  tests/                          Shared core tests
  scripts/run_tests.py            Runs each platform test suite in isolation
  .github/specs/                  Lightweight feature specs for larger changes
  .specify/memory/constitution.md Project guardrails for AI-assisted work
  spec.md                         Project specification
  future-upgrades.md              Roadmap
  CHANGELOG.md                    Human-readable change log
```

## Supported Platforms

| Platform | Archive import | API import | Primary import command |
| --- | --- | --- | --- |
| Facebook | JSON-first Download Your Information exports | Meta Graph API, if permitted | `import-export` |
| X | X account archives, including JS-wrapper archive files | Official X API, if permitted | `import-archive` |
| LinkedIn | CSV and JSON LinkedIn data archives | LinkedIn API, if permitted | `import-archive` |
| Local UI | Reads `data/<platform>/activity.db` (no archive import of its own; ingestion is delegated to the per-platform CLIs) | — | `./web/start.sh --background` (binds `http://localhost:7171`) |
| URL Collector | Scrapes public posts from Facebook, Instagram, LinkedIn, Teams & WhatsApp page/group URLs | — | `python url_collector.py add <url>` or `bulk-add <csv>` |

Each platform has its own README with platform-specific data download and credential notes:

- [Facebook Activity Logger](facebook-activity-logger/README.md)
- [X Activity Logger](x-activity-logger/README.md)
- [LinkedIn Activity Logger](linkedin-activity-logger/README.md)

## Setup

Use Python 3.11 or newer.

Create a virtual environment from the repository root:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
```

This installs the shared `profile_activity_core` package and development dependencies from [pyproject.toml](pyproject.toml).

If you only want to run one platform in isolation, you can still install that platform's pinned requirements:

```bash
cd x-activity-logger
python -m pip install -r requirements.txt
```

The root editable install is preferred for development because it includes the shared core package and test runner.

## Quick start (dashboard)

If you want the dashboard as your default onboarding path:

> **TL;DR** — run **`make web`** from the repo root to do all four steps below in one command. The per-step explanations that follow are for when you need them.

1. **Install** — `python3 -m venv .venv && . .venv/bin/activate && python -m pip install -e ".[dev]"`
   (see [Setup](#setup) for the full rationale).
2. **Seed** every platform's database so the dashboard has a schema to read.

   **`make seed`** is the one-line wrapper that runs the same loop and reuses the `.venv` from step 1. Or do it by hand:
   ```bash
   for p in facebook x linkedin; do
     (cd ${p}-activity-logger && python -m src.main init-db)
   done
   ```
   *This creates the schema only* — to see actual rows, run one platform's
   `import-archive` or `import-export` from [Platform CLI Usage](#platform-cli-usage).
3. **Boot the dashboard**:
   ```bash
   ./web/start.sh --background
   ```
4. **Open** `http://localhost:7171` in a browser.

   If you get `401`, authentication is enabled — set `DASHBOARD_USERNAME`
   / `DASHBOARD_PASSWORD` (or `DASHBOARD_TOKEN`) before launching, or see
   [`web/README.md`](web/README.md) *Auth gating*.

Full route list, all limitations, and the reverse-proxy recipe for
sharing beyond localhost live in [`web/README.md`](web/README.md) and
[`web/proxy/README.md`](web/proxy/README.md).

## Platform CLI Usage

Run platform commands from that platform's directory. Each platform CLI uses its local `.env` file when present.

### Facebook

```bash
cd facebook-activity-logger
cp .env.example .env
python -m src.main init-db
python -m src.main import-export --path ./data/imports/facebook-export
python -m src.main list-activity --limit 100
python -m src.main export-json --output ./data/exports/activity.json
python -m src.main export-csv --output ./data/exports/activity.csv
python -m src.main report --output ./data/reports/activity-summary.md
```

Optional Graph API import:

```bash
python -m src.main import-graph --since 2025-01-01
```

Set `FACEBOOK_ACCESS_TOKEN` in `facebook-activity-logger/.env` before using Graph API import.

### X

```bash
cd x-activity-logger
cp .env.example .env
python -m src.main init-db
python -m src.main import-archive --path ./data/imports/x-archive
python -m src.main list-activity --limit 100
python -m src.main export-json --output ./data/exports/activity.json
python -m src.main export-csv --output ./data/exports/activity.csv
python -m src.main report --output ./data/reports/activity-summary.md
```

Optional X API import:

```bash
python -m src.main import-api --since 2025-01-01
```

Set `X_API_BEARER_TOKEN` and `X_USER_ID` in `x-activity-logger/.env` before using API import.

### LinkedIn

```bash
cd linkedin-activity-logger
cp .env.example .env
python -m src.main init-db
python -m src.main import-archive --path ./data/imports/linkedin-archive
python -m src.main list-activity --limit 100
python -m src.main export-json --output ./data/exports/activity.json
python -m src.main export-csv --output ./data/exports/activity.csv
python -m src.main report --output ./data/reports/activity-summary.md
```

Optional LinkedIn API import:

```bash
python -m src.main import-api --since 2025-01-01
```

Set `LINKEDIN_ACCESS_TOKEN` and `LINKEDIN_PERSON_URN` in `linkedin-activity-logger/.env` before using API import.

### URL Page & Group Collector

The URL collector (`url_collector.py`) tracks pages and groups by URL and scrapes
publicly visible posts into the local `data/urls.db` SQLite database. It also
exports collected posts as CSV, Markdown, and PDF reports, and can generate a
deduplicated leads list with extracted contact info (email, phone, Telegram,
WhatsApp, website).

**Add a single URL:**

```bash
python url_collector.py add https://www.linkedin.com/groups/123456/ --label "My Group"
```

**Bulk-add URLs from a CSV file:**

```bash
python url_collector.py bulk-add my-pages.csv --collect
```

The CSV should have `url,label` columns (header row optional). A downloadable
template is available at `reports/bulk-urls-template.csv`. Example CSV:

```csv
url,label
https://www.facebook.com/YourPage,Your Facebook Page
https://www.instagram.com/your_username/,Your Instagram Profile
https://www.linkedin.com/company/your-company/,Your LinkedIn Company
https://www.linkedin.com/groups/123456/,Your LinkedIn Group
https://www.linkedin.com/in/your-profile-id/,Your LinkedIn Profile
https://teams.microsoft.com/l/team/19:abc123@thread.tacv2/conversations?groupId=abc123,Your Teams Group
https://chat.whatsapp.com/AbCdEfGhIjKlMnOp,Your WhatsApp Group
```

**Collect posts from tracked URLs:**

```bash
python url_collector.py collect           # pending + failed URLs only
python url_collector.py collect --all     # all tracked URLs (scheduled)
python url_collector.py collect 3         # a specific URL by ID
```

**Export collected data:**

```bash
python url_collector.py export --format csv           # CSV (default)
python url_collector.py export --format json          # JSON
python url_collector.py export --format md            # Markdown
python url_collector.py export --format pdf           # PDF
python url_collector.py leads-export --format csv     # Deduplicated leads (authors + contacts)
python url_collector.py leads-export --format json    # JSON with pagination (total, has_more)
```

**Available platforms:** Facebook (pages & groups), Instagram (pages), LinkedIn
(pages, profiles & groups), Microsoft Teams (groups), WhatsApp (groups).

For restricted content, set the relevant auth cookie env var:

```bash
export LINKEDIN_COOKIE='li_at=...'
export FACEBOOK_COOKIE='c_user=...; xs=...'
export INSTAGRAM_COOKIE='sessionid=...'
export TEAMS_COOKIE='...'
```

## Configuration

Each platform loads environment variables from its own `.env` file.

Common setting:

- `DATABASE_PATH`: optional path to the SQLite database. Relative paths are resolved from the platform directory.

Platform API settings:

- Facebook: `FACEBOOK_ACCESS_TOKEN`
- X: `X_API_BEARER_TOKEN`, `X_USER_ID`
- LinkedIn: `LINKEDIN_ACCESS_TOKEN`, `LINKEDIN_PERSON_URN`

For local smoke tests without writing to the default platform DB path, override `DATABASE_PATH`:

```bash
DATABASE_PATH=/tmp/x-activity.db python -m src.main init-db
```

## Normalized Activity Schema

All platforms normalize records into this shape:

```json
{
  "id": "",
  "source": "",
  "activity_type": "",
  "title": "",
  "body": "",
  "url": "",
  "created_at": "",
  "updated_at": "",
  "actor": "",
  "target": "",
  "metadata": {}
}
```

SQLite tables:

- `activities`
- `imports`
- `profiles`
- `raw_items`

Shared schema and persistence behavior live in `profile_activity_core`.

## Development

Install from the repository root:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
```

Project conventions:

- Put shared behavior in `profile_activity_core`.
- Keep platform code focused on parsers, importers, API clients, and thin CLI adapters.
- Add parser/importer fixtures under the relevant platform's `tests/fixtures/`.
- Keep tests credential-free and personal-data-free.
- Preserve backward-compatible platform CLI commands unless a breaking change is explicitly planned.

## Testing

Run shared core tests:

```bash
python3 -m pytest -q
```

Run every platform test suite in isolated subprocesses:

```bash
python scripts/run_tests.py
```

The platform test runner intentionally runs each platform from its own directory so each local `src` package resolves correctly.

Current fixture coverage includes:

- Facebook JSON export examples for comments and posts.
- X JS-wrapper archive examples and multi-list JSON archive behavior.
- LinkedIn CSV and JSON archive examples.
- Raw item dedupe checks for repeated imports.

## Contributing

PR / commit / test conventions, plus per-package reading order, live in [CONTRIBUTING.md](CONTRIBUTING.md). Before sending changes, run `python3 -m pytest -q` from the repo root to confirm a clean test baseline.

## Spec-Driven Workflow

Medium-to-large features should start from a lightweight feature spec in [.github/specs/](.github/specs/). The standing project guardrails live in [.specify/memory/constitution.md](.specify/memory/constitution.md).

Use specs for:

- Shared core changes
- Importer state or schema changes
- CLI behavior changes across platforms
- Local API/dashboard work
- Plugin architecture
- AI, semantic search, recommendation, or automation features

Specs are optional for:

- Small fixture additions
- Simple bug fixes
- Minor documentation edits
- Mechanical refactors with no behavior change

Useful spec files:

- [Spec workflow README](.github/specs/README.md)
- [Feature spec template](.github/specs/template.md)
- [Improved CLI UX seed spec](.github/specs/improved-cli-ux/spec.md)
- [Project constitution](.specify/memory/constitution.md)

## Roadmap And Changelog

- [Project specification](spec.md)
- [Future upgrades roadmap](future-upgrades.md)
- [Changelog](CHANGELOG.md)

The roadmap describes planned work. The changelog records completed repository changes.

## Current Limitations

- CLI filtering and pagination are planned but not fully implemented yet.
- Invalid-record persistence is planned; current validation rejects invalid activities in strict database paths.
- Incremental imports are partially prepared through dedupe behavior but do not yet skip unchanged files before parsing.
- API importers are intentionally conservative and depend on valid platform permissions.
- Dashboard, local API, plugin architecture, AI summarization, and semantic search remain future work.
