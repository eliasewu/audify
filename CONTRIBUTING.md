# Contributing to Audify

Thanks for your interest! This file is intentionally short — its job is to make sure you land in the **right README** before you touch code, and to spell out the lightweight PR / commit / test conventions the project follows. If you are here to land a change, the order below is the order we recommend reading in.

## 1. Read first, code second

The dashboard, the per-platform importers, and the shared core each have their own README. Almost every "where do I put this?" question is answered there.

| If your change is in…        | Read this first                                                           |
| ---------------------------- | ------------------------------------------------------------------------- |
| `web/` (dashboard / API)     | [`web/README.md`](web/README.md)                                          |
| `facebook-activity-logger/`  | [`facebook-activity-logger/README.md`](facebook-activity-logger/README.md)|
| `x-activity-logger/`         | [`x-activity-logger/README.md`](x-activity-logger/README.md)              |
| `linkedin-activity-logger/` | [`linkedin-activity-logger/README.md`](linkedin-activity-logger/README.md) |
| `profile_activity_core/`     | the *Repository layout* section of the root [`README.md`](README.md), then the §7 recap below |
| Cross-platform, ambiguous    | the *Spec-Driven Workflow* section of the root [`README.md`](README.md)  |

When in doubt, search the existing code for an analogous component (e.g. another per-platform importer) and follow its conventions rather than inventing new ones. The three per-platform CLIs are intentionally close cousins — divergence between them is a bug.

The repo root ships a [`Makefile`](Makefile) — `make web` is the one-shot onboarding path (creates `.venv`, runs `pip install -e ".[dev]"`, seeds every platform's database, and boots the dashboard on <http://localhost:7171>); `make web-stop` tears a running dashboard back down; the per-platform `make seed-facebook`, `make seed-x`, and `make seed-linkedin` reuse the venv so a contributor iterating on one importer doesn't have to re-run `init-db` for the other two; the umbrella `make seed` chains the three per-platform `init-db` steps so a contributor who only needs to refresh schemas doesn't have to re-run `make web`'s install + dashboard boot. Run `make help` for the full list. This mirrors the four-step path in README's [Quick start (dashboard)](README.md#quick-start-dashboard) section — README is the source of truth if the two ever disagree.

### Single-platform iteration

When iterating on **one** importer (e.g. extending `x-activity-logger`'s `import-archive` parser for a new export shape), the per-platform `make seed-<slug>` targets save the cost of re-running `init-db` for the other two platforms:

- `make seed-facebook` — `init-db` only for `facebook-activity-logger`.
- `make seed-x` — `init-db` only for `x-activity-logger`.
- `make seed-linkedin` — `init-db` only for `linkedin-activity-logger`.

These reuse the venv that `make web` already created and skip the install + dashboard-boot steps, so the iteration loop is short. They are **not** a substitute for the full bootstrap — run `make web` once to install dev dependencies and create `.venv/`, then reach for these on each subsequent iteration. If you are iterating across every platform and just need to refresh all three schemas, the umbrella `make seed` (which depends on the three per-platform targets above) is the picker-of-three shortcut.

The canonical per-platform target list lives in the top-of-file comment block of the repo's [`Makefile`](Makefile), and the recipes in the `define do-seed` macro near the bottom of the file. If you add a new per-platform slug (e.g. `make seed-bluesky`), update **four** places in lockstep: the `Makefile`'s `.PHONY` line, the comment-block target list at the top of `Makefile`, the bullet list above, and the `seed:` umbrella target's dependency line in `Makefile` so the all-three refresh picks up the new slug.

## 2. Pull requests

* **One PR per change.** A PR that fixes a bug in `x-activity-logger` and a UI tweak in the dashboard is two PRs.
* **Touch the smallest surface area that solves the problem.** Refactors ride along separately.
* **Reference what you read.** If you made a design decision because `web/README.md` says the dashboard is read-only, say so in the PR description. Future contributors will thank you.
* **Run the suite locally first.** See §4. CI is the second line of defense, not the first.
* **Update docs in the same PR** when behavior changes. The dashboard's API quick reference in `web/templates/index.html` is part of the codebase.
* **New files belong where they fit.** Don't add a `utils/logger.py` if the existing module already handles logging; ask first if you're unsure.
* **Backward-compatible by default.** Breaking changes (renamed endpoints, schema changes, removed modules) need a one-line migration note in the PR body.

## 3. Commits

* The subject line is short and imperative: `Add iter_activities to Database`, not `Added iter_activities` or `WIP: iter_activities thing`.
* Group a coherent change per commit; refactors and feature work ride in separate commits even inside the same PR.
* No drive-by reformatting mixed with logic. Reviewers can split a noisy PR; they can't easily split a commit that contains the bug fix and the surrounding `black`-reformatted untouched code.
* Reference the issue or PR number when there is one (`Add /api/imports (#42)`).

## 4. Tests

* The project uses **`pytest`** — run `python3 -m pytest -q` from the repo root (substitute `python` if your platform exposes that name; macOS and most Linux distros do, Debian does not).
* Integration tests that touch the dashboard use FastAPI's in-process `TestClient`; the existing `tests/test_web_import_endpoint.py` is the canonical pattern to copy.
* Tests for the SQLite layer live in `tests/test_core_database.py`; add new ones close to the file under test.
* Bug fixes should land with a test that reproduces the original failure. New features should land with at least one happy-path test and at least one boundary / negative test.
* If your change is docs-only or refactor-only with no behavior change, skip the test, but say in the PR description that no test was added and why.

## 5. Code style

* PEP 8, type hints on new public functions, docstrings on new public modules.
* Match the surrounding file. We optimize for the next reader, not the original author.
* No new top-level mutable globals. Constants that the rest of the package needs go in the module the package already exposes.
* Prefer stdlib over third-party packages. If you want to add a dependency, justify it in the PR body — the project is intentionally minimal.

## 6. Specs and feature work

For anything beyond a small fix or fixture addition, write a lightweight spec in [`.github/specs/`](.github/specs/) before opening the PR. The root [`README.md`](README.md) has a *Spec-Driven Workflow* section that explains what's optional and what isn't, and links to the standing project guardrails in [`.specify/memory/constitution.md`](.specify/memory/constitution.md).

## 7. Where work happens (recap)

* `facebook-activity-logger/`, `x-activity-logger/`, `linkedin-activity-logger/` — per-platform importers (CLI ingestion).
* `web/` — the local dashboard and HTTP API.
* `profile_activity_core/` — shared cross-platform behavior (Database, models, analytics).
* `tests/` — pytest suite, mirroring the package layout.

If your change needs to live in more than one of those, prefer pulling shared logic into `profile_activity_core/` rather than duplicating it.

---

That's it. The READMEs linked above will give you the substance; this file just makes sure you find them.
