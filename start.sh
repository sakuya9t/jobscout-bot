#!/usr/bin/env bash
# Start JobScout as a detached process that survives the current SSH session.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
run_dir="${JOBSCOUT_RUN_DIR:-$root/.run}"
pid_file="${JOBSCOUT_PID_FILE:-$run_dir/jobscout.pid}"
console_log="${JOBSCOUT_CONSOLE_LOG:-$root/logs/jobscout.log}"
host="${JOBSCOUT_HOST:-0.0.0.0}"
port="${JOBSCOUT_PORT:-${PORT:-8000}}"

mkdir -p "$run_dir" "$(dirname "$console_log")" "$(dirname "$pid_file")"

if [[ -f "$pid_file" ]]; then
  old_pid="$(<"$pid_file")"
  if [[ "$old_pid" =~ ^[0-9]+$ ]] && kill -0 "$old_pid" 2>/dev/null; then
    command_line="$(ps -p "$old_pid" -o args= 2>/dev/null || true)"
    if [[ "$command_line" == *"app.cli serve"* ]]; then
      echo "JobScout is already running (PID $old_pid)."
      exit 0
    fi
    echo "PID $old_pid belongs to another process; removing stale PID file."
  fi
  echo "Removing stale PID file: $pid_file"
  rm -f "$pid_file"
fi

if ! command -v setsid >/dev/null 2>&1; then
  echo "Error: setsid is required to detach JobScout from the SSH session." >&2
  exit 1
fi

cd "$root"
umask 027

# nohup ignores a terminal hangup; setsid also moves the server into a new session.
# The bundled wrapper selects .venv/bin/python when the project venv exists.
nohup setsid "$root/jobscout" serve --host "$host" --port "$port" "$@" \
  </dev/null >>"$console_log" 2>&1 &
pid=$!
printf '%s\n' "$pid" >"$pid_file"

# Catch immediate failures (bad configuration, occupied port, missing dependency)
# while keeping normal startup quick.
sleep "${JOBSCOUT_STARTUP_GRACE_SECONDS:-2}"
if ! kill -0 "$pid" 2>/dev/null; then
  rm -f "$pid_file"
  echo "JobScout failed to start. Recent log output:" >&2
  tail -n 20 "$console_log" >&2 || true
  exit 1
fi

echo "JobScout started (PID $pid) at http://$host:$port"
echo "Log: $console_log"
