# Makefile at the repository root for the Audify Local UI
# dashboard.
#
#   make web          One-shot: create venv, install dev deps, seed every
#                     platform's database (schema only), and boot the
#                     dashboard in the background on http://localhost:7171.
#
#   make web-stop     Tear down a running dashboard.
#
#   make help              Show every target and its one-line description.
#
#   make seed              Init all three platforms' DBs in one go — depends
#                          on the per-platform targets below (reuses .venv).
#
#   make seed-facebook     Init only facebook-activity-logger's DB (reuses .venv).
#   make seed-x            Init only x-activity-logger's DB (reuses .venv).
#   make seed-linkedin     Init only linkedin-activity-logger's DB (reuses .venv).
#
# The `make web` recipe mirrors README.md *Quick start (dashboard)* step-by-step
# but bundles them into a single command, so a new contributor doesn't have to
# copy-paste from three sections of the README. The per-platform `make seed-<name>`
# targets reuse the venv that `make web` sets up but skip the install + dashboard
# boot — useful when iterating on a single platform's importer. The `make seed`
# umbrella chains all three when you just want to refresh every schema without
# re-running the full onboarding.

.PHONY: help web web-stop seed seed-facebook seed-x seed-linkedin

help:        ## Show one-line descriptions for every target.
	@awk 'BEGIN {FS = ":.*##"} /^[a-zA-Z_-]+:.*##/ {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

web:         ## One-shot: venv + pip install + seed 3 platforms + boot dashboard on :7171.
	@echo ">>> [1/3] Create venv and install the project (editable + dev deps)."
	@if [ ! -d .venv ]; then \
		python3 -m venv .venv; \
	fi
	.venv/bin/python -m pip install -e ".[dev]"
	@echo ""
	@echo ">>> [2/3] Seed every platform's database (schema only)."
	@for p in facebook x linkedin; do \
		if [ -d "$${p}-activity-logger" ]; then \
			(cd "$${p}-activity-logger" && ../.venv/bin/python -m src.main init-db); \
		else \
			echo "    (skipped $${p}-activity-logger -- not cloned)"; \
		fi; \
	done
	@echo ""
	@echo ">>> [3/3] Boot the dashboard in the background."
	./web/start.sh --background
	@echo ""
	@echo "Done. Dashboard: http://localhost:7171"

web-stop:    ## Tear down a running dashboard.
	./web/start.sh --stop

# Reusable recipe helper: seed a single platform's database. Used by the
# per-platform targets below -- do not call it directly. Mirrors the
# "(skipped ... -- not cloned)" branch the `web` target's seed loop emits
# when a platform package isn't present locally.
define do-seed
	@if [ -d "$(1)-activity-logger" ]; then \
		(cd "$(1)-activity-logger" && ../.venv/bin/python -m src.main init-db); \
	else \
		echo "    (skipped $(1)-activity-logger -- not cloned)"; \
	fi
endef

seed-facebook:  ## Init only facebook-activity-logger's DB (reuses .venv).
	$(call do-seed,facebook)

seed-x:         ## Init only x-activity-logger's DB (reuses .venv).
	$(call do-seed,x)

seed-linkedin:  ## Init only linkedin-activity-logger's DB (reuses .venv).
	$(call do-seed,linkedin)

seed: seed-facebook seed-x seed-linkedin  ## Init all three platforms' DBs in one go (reuses .venv).
