#!/bin/zsh
# ABOUTME: Throwaway control plane for smoke tests: its own port, Postgres database, and data folder
# ABOUTME: under $TMPDIR, never prod's. Subcommands: up [--live] [checkout], seed [--live], down.
set -euo pipefail

REPO_DIR="${0:A:h:h}"
PORT="${SWARM_STAGING_PORT:-8799}"
STAGING_ROOT="${TMPDIR:-/tmp}"
STAGING_ROOT="${STAGING_ROOT%/}/swarm-staging"
STATE_FILE="$STAGING_ROOT/current.env"
# Same PATH the prod launchd service gets (scripts/install-service.sh), so agents see the same tools.
LOGIN_PATH="$(zsh -lc 'print -r -- $PATH' 2>/dev/null || echo /opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin)"

die() {
  print -u2 -- "staging: $*"
  exit 1
}

usage() {
  cat <<'USAGE'
Usage: scripts/staging.sh <command>

  up [--live] [checkout]  start a staging control plane from <checkout> (default: this worktree)
                          on http://127.0.0.1:8799 with its own database and data folder.
                          --live also lets pi reach OpenRouter for the cheap-tier smoke runs.
  seed [--live]           create the smoke projects, wait for them, and print per-project results.
                          --live needs the server to be up with --live.
  down                    stop the server, drop its database, and delete its data folder.

Env: SWARM_STAGING_PORT (default 8799), SWARM_STAGING_TIMEOUT (seconds to wait in seed).
USAGE
}

load_state() {
  [[ -f "$STATE_FILE" ]] || die "nothing is up (no $STATE_FILE); run: scripts/staging.sh up"
  local key value
  while IFS='=' read -r key value; do
    case "$key" in
      STAGE_DIR|CHECKOUT|DB_NAME|PORT|PID|LIVE) typeset -g "STATE_$key=$value" ;;
    esac
  done < "$STATE_FILE"
}

server_alive() {
  [[ -n "${STATE_PID:-}" ]] && kill -0 "$STATE_PID" 2>/dev/null
}

cmd_up() {
  local live=0 checkout=""
  for arg in "$@"; do
    case "$arg" in
      --live) live=1 ;;
      -*) die "unknown option $arg" ;;
      *) checkout="$arg" ;;
    esac
  done
  checkout="${checkout:-$REPO_DIR}"
  [[ -d "$checkout/server" ]] || die "$checkout has no server/ folder"
  checkout="${checkout:A}"
  local python="$checkout/server/.venv/bin/python"
  [[ -x "$python" ]] || die "missing $python; run: cd $checkout/server && uv venv --python 3.13 .venv && uv pip install --python .venv/bin/python -r requirements.txt"
  if [[ -f "$STATE_FILE" ]]; then
    load_state
    die "a staging run is already recorded (port $STATE_PORT); run: scripts/staging.sh down"
  fi
  if curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
    die "something already answers on :$PORT; set SWARM_STAGING_PORT to another port"
  fi

  local stamp stage db
  stamp="$(date +%Y%m%d%H%M%S)"
  stage="$STAGING_ROOT/$stamp"
  db="swarm_staging_$stamp"
  mkdir -p "$stage/data"
  chmod 700 "$stage"
  if ! psql -X -q -v ON_ERROR_STOP=1 -d postgres -c "CREATE DATABASE \"$db\"" >/dev/null; then
    rm -rf -- "$stage"
    die "could not create database $db"
  fi

  # `env -i` keeps prod's SWARM_* variables and ~/swarm-data/.env out of this process. The paths
  # below send every read and write (data, worktrees, runs, codex sessions, hermes key) to $stage.
  local -a environment=(
    "PATH=$HOME/.local/bin:$HOME/.opencode/bin:$HOME/.grok/bin:$HOME/.cargo/bin:$LOGIN_PATH"
    "HOME=$HOME"
    # Agents run from their task worktree, so `python -m swarm.ctl` must find this checkout's code.
    "PYTHONPATH=$checkout/server"
    "SWARM_DATA_DIR=$stage/data"
    "SWARM_DATABASE_URL=postgresql://localhost/$db"
    "SWARM_PORT=$PORT"
    "SWARM_LISTEN_ON_TAILNET=false"
    "SWARM_ALERT_TARGET="
    "SWARM_ENV_FILE=$stage/data/no-such.env"
    "SWARM_CODEX_SESSIONS_DIR=$stage/data/codex-sessions"
    "GIT_AUTHOR_NAME=swarm-staging" "GIT_AUTHOR_EMAIL=staging@localhost"
    "GIT_COMMITTER_NAME=swarm-staging" "GIT_COMMITTER_EMAIL=staging@localhost"
  )
  # Only --live reads the OpenRouter key, from ~/.hermes/.env as prod does; fake runs never see it.
  if (( ! live )); then
    environment+=("SWARM_HERMES_ENV_FILE=$stage/data/no-such-hermes.env")
  fi

  ( cd "$checkout/server" && exec env -i "${environment[@]}" "$python" -m swarm.serve ) \
    >"$stage/server.log" 2>&1 </dev/null &
  local pid=$!
  printf 'STAGE_DIR=%s\nCHECKOUT=%s\nDB_NAME=%s\nPORT=%s\nPID=%s\nLIVE=%s\n' \
    "$stage" "$checkout" "$db" "$PORT" "$pid" "$live" > "$STATE_FILE"
  typeset -g STATE_PID="$pid"

  local healthy=0
  for _ in {1..60}; do
    if curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
      healthy=1
      break
    fi
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
  done
  if (( ! healthy )); then
    print -u2 -- "staging: the server did not come up; last log lines:"
    tail -n 20 "$stage/server.log" >&2 || true
    cmd_down
    exit 1
  fi
  print -- "staging up on http://127.0.0.1:$PORT (pid $pid, live=$live)"
  print -- "  checkout $checkout"
  print -- "  database $db"
  print -- "  data     $stage/data"
  print -- "  log      $stage/server.log"
}

cmd_seed() {
  local live=0
  for arg in "$@"; do
    case "$arg" in
      --live) live=1 ;;
      *) die "unknown option $arg" ;;
    esac
  done
  load_state
  server_alive || die "the staging server is not running; see $STATE_STAGE_DIR/server.log, then down and up again"
  if (( live )) && [[ "$STATE_LIVE" != 1 ]]; then
    die "--live needs the server started with: scripts/staging.sh up --live"
  fi
  local timeout="${SWARM_STAGING_TIMEOUT:-$(( live ? 900 : 600 ))}"
  local -a args=(
    --url "http://127.0.0.1:$STATE_PORT"
    --stage-dir "$STATE_STAGE_DIR"
    --dsn "postgresql://localhost/$STATE_DB_NAME"
    --timeout "$timeout"
  )
  (( live )) && args+=(--live)
  "$STATE_CHECKOUT/server/.venv/bin/python" "$REPO_DIR/scripts/staging_seed.py" "${args[@]}"
}

cmd_down() {
  if [[ ! -f "$STATE_FILE" ]]; then
    print -- "staging: nothing to tear down"
    return 0
  fi
  load_state
  local stage="$STATE_STAGE_DIR" db="$STATE_DB_NAME"
  # Refuse to act on anything that is not this script's own staging layout.
  [[ "$db" =~ ^swarm_staging_[0-9]{14}$ ]] || die "refusing to drop database '$db'"
  [[ "$stage" == "$STAGING_ROOT"/[0-9]* ]] || die "refusing to delete '$stage'"

  if server_alive; then
    kill -TERM "$STATE_PID" 2>/dev/null || true
    for _ in {1..40}; do
      kill -0 "$STATE_PID" 2>/dev/null || break
      sleep 0.5
    done
    kill -0 "$STATE_PID" 2>/dev/null && kill -KILL "$STATE_PID" 2>/dev/null || true
  fi
  # Agents the server started live under $stage; stop any that outlived it.
  local leftovers
  leftovers="$(pgrep -f -- "$stage" || true)"
  [[ -n "$leftovers" ]] && kill -TERM ${(f)leftovers} 2>/dev/null || true

  psql -X -q -v ON_ERROR_STOP=1 -d postgres -c "DROP DATABASE IF EXISTS \"$db\" WITH (FORCE)" >/dev/null \
    || die "could not drop $db; state kept so you can retry down"
  rm -rf -- "$stage"
  rm -f -- "$STATE_FILE"
  print -- "staging down: dropped $db and removed $stage"
}

case "${1:-}" in
  up) shift; cmd_up "$@" ;;
  seed) shift; cmd_seed "$@" ;;
  down) shift; cmd_down ;;
  -h|--help|help|"") usage ;;
  *) usage >&2; exit 2 ;;
esac
