#!/usr/bin/env bash
# Start the Audify web dashboard on port 7171.
#
# Usage:
#   ./web/start.sh              # foreground
#   ./web/start.sh --background # background, writes PID to web/uvicorn.pid
#   ./web/start.sh --stop       # stop a previously-started background instance
#
# On systems without `apt` or `python3-venv` available, dependents were
# installed with `pip install --user --break-system-packages` into the
# user's site-packages. We add that path automatically so the script
# works without manual PYTHONPATH wrangling.

set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${PORT:-7171}"
HOST="${HOST:-0.0.0.0}"
LOG_LEVEL="${WEB_LOG_LEVEL:-info}"  # uvicorn log-level; default `info` enables access logs so `/api/...` and `/` requests show up in web/uvicorn.log as `INFO: <remote-ip> - "GET ..." 200 OK`. Set `WEB_LOG_LEVEL=warning` to silence.
LOG_FILE="$REPO_ROOT/web/uvicorn.log"
PID_FILE="$REPO_ROOT/web/uvicorn.pid"

# Source web/.env if present so DASHBOARD_USERNAME / DASHBOARD_PASSWORD /
# DASHBOARD_TOKEN survive reboots without re-exporting on every shell.
# web/.env is gitignored and chmod 600 by the contributor; web/.env.example
# is the committed template. `set -a` auto-exports every assigned var so
# DASHBOARD_* flows into uvicorn's env without further wiring. Inlined env
# vars (e.g. `DASHBOARD_PASSWORD=... start.sh`) keep working because they
# override what was sourced here -- last-write-wins.
if [[ -f "$REPO_ROOT/web/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$REPO_ROOT/web/.env"
  set +a
fi

# Sanity-check: the auth gate (in `_load_auth_config`) only HONORS auth
# when DASHBOARD_TOKEN is set (bearer) OR (DASHBOARD_USERNAME AND DASHBOARD_PASSWORD
# BOTH set) (basic). Anything else -- blank token AND missing username,
# blank token AND missing password (or both username set with empty
# password), etc. -- falls through to "open", which on a publicly reachable
# dashboard is a silent regression of the security baseline. Surface a
# loud warning so a typo doesn't quietly disable auth on the next make web.
# shellcheck disable=SC2153
[[ -z "${DASHBOARD_TOKEN:-}" && ( -z "${DASHBOARD_USERNAME:-}" || -z "${DASHBOARD_PASSWORD:-}" ) ]] && \
  echo "WARNING: web/.env sourced but auth config is incomplete -- need DASHBOARD_TOKEN, OR (DASHBOARD_USERNAME AND DASHBOARD_PASSWORD); the auth gate stays OPEN on next start.sh / make web." >&2

# Add user-site if pip was bootstrapped there (PEP 668 workaround on
# Debian-style systems where venv is missing).
USER_SITE="$(python3 -c 'import site; print(site.getusersitepackages())' 2>/dev/null || true)"
if [[ -n "${USER_SITE}" && -d "${USER_SITE}" ]]; then
  export PYTHONPATH="${USER_SITE}${PYTHONPATH:+:${PYTHONPATH}}"
fi

cd "$REPO_ROOT"

stop() {
  if [[ -f "$PID_FILE" ]]; then
    pid="$(cat "$PID_FILE")"
    if kill -0 "$pid" 2>/dev/null; then
      echo "Stopping uvicorn (pid=$pid)"
      kill "$pid" || true
      # Give uvicorn time to drain in-flight requests before escalation.
      for _ in 1 2 3 4 5; do
        if ! kill -0 "$pid" 2>/dev/null; then
          break
        fi
        sleep 1
      done
      if kill -0 "$pid" 2>/dev/null; then
        kill -9 "$pid" 2>/dev/null || true
      fi
    fi
    rm -f "$PID_FILE"
  fi
  # Orphan-without-PID fallback: a previous run may have killed uvicorn
  # out-of-band (`kill -9` from CI, OOM, manual teardown) which leaves
  # web/uvicorn.pid stale AND port $PORT still held by a confirmed
  # listener. Without this fallback, the next `start.sh --background`
  # launch races the stale process: uvicorn fails to bind, the
  # readiness probe still hits the old /api/health 200 -- so start.sh
  # reports success and the new uvicorn never starts, leaving auth
  # gating silently disabled. Narrow pattern kills only our app, not
  # unrelated uvicorns -- safe to run under `set -e` because of `|| true`.
  pkill -f "uvicorn web.app:app" 2>/dev/null || true
  # SIGTERM is async: between `pkill` returning and `nohup ... &`
  # re-binding, the kernel may not yet have released port $PORT. If we
  # re-launch too soon the new uvicorn fails with AddressInUse, dies
  # silently, and the readiness probe loop in `--background` answers
  # against the still-bound old uvicorn -- start.sh reports success
  # but the auth-enforcing replacement never came up. Wait briefly for
  # the port to actually free; fall back to a flat sleep if `ss` is
  # unavailable (rare on Linux but cheap to defensively handle).
  if command -v ss >/dev/null 2>&1; then
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      if ! ss -tln 2>/dev/null | grep -q ":$PORT[[:space:]]"; then
        break
      fi
      sleep 0.2
    done
  else
    sleep 1
  fi
}

case "${1:-}" in
  --stop)
    stop
    exit 0
    ;;
  --background)
    stop
    : > "$LOG_FILE"
    nohup python3 -m uvicorn web.app:app \
      --host "$HOST" --port "$PORT" \
      --log-level "$LOG_LEVEL" \
      < /dev/null >> "$LOG_FILE" 2>&1 &
    echo $! > "$PID_FILE"
    # Verify the server actually came up before claiming success. The budget is
    # generous (30 attempts × 0.5s sleep = ~15s typical, ~45s worst case) so a cold
    # import of profile_activity_core after a fresh `pip install -e ".[dev]"` doesn't
    # race the probe and falsely fail `make web`. `/api/health` is intentionally
    # auth-exempt so this probe can succeed without credentials.
    for _ in {1..30}; do
      if curl -fsS --max-time 1 "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
        echo "Started uvicorn on http://${HOST}:${PORT} (pid=$(cat "$PID_FILE"))"
        echo "Logs: $LOG_FILE"
        exit 0
      fi
      sleep 0.5
    done
    echo "ERROR: uvicorn did not respond to /api/health within 30 attempts." >&2
    echo "See $LOG_FILE for details." >&2
    exit 1
    ;;
  *)
    exec python3 -m uvicorn web.app:app \
      --host "$HOST" --port "$PORT" \
      --log-level "$LOG_LEVEL"
    ;;
esac
