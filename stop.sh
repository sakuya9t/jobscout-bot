#!/usr/bin/env bash
# Gracefully stop the detached JobScout process started by start.sh.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
run_dir="${JOBSCOUT_RUN_DIR:-$root/.run}"
pid_file="${JOBSCOUT_PID_FILE:-$run_dir/jobscout.pid}"
stop_timeout="${JOBSCOUT_STOP_TIMEOUT_SECONDS:-30}"

if [[ ! -f "$pid_file" ]]; then
  echo "JobScout is not running (no PID file)."
  exit 0
fi

pid="$(<"$pid_file")"
if [[ ! "$pid" =~ ^[0-9]+$ ]]; then
  echo "Removing invalid PID file: $pid_file"
  rm -f "$pid_file"
  exit 0
fi

if ! kill -0 "$pid" 2>/dev/null; then
  echo "JobScout is not running; removing stale PID file."
  rm -f "$pid_file"
  exit 0
fi

# A PID can be reused after a crash/reboot. Never signal an unrelated process.
command_line="$(ps -p "$pid" -o args= 2>/dev/null || true)"
if [[ "$command_line" != *"app.cli serve"* ]]; then
  echo "PID $pid does not belong to a JobScout server; removing stale PID file." >&2
  rm -f "$pid_file"
  exit 1
fi

if [[ ! "$stop_timeout" =~ ^[0-9]+$ ]]; then
  echo "JOBSCOUT_STOP_TIMEOUT_SECONDS must be a non-negative integer." >&2
  exit 2
fi

echo "Stopping JobScout (PID $pid)..."
kill -TERM "$pid"

# Poll four times per second so a clean shutdown returns promptly.
attempts=$((stop_timeout * 4))
for ((i = 0; i < attempts; i++)); do
  if ! kill -0 "$pid" 2>/dev/null; then
    rm -f "$pid_file"
    echo "JobScout stopped."
    exit 0
  fi
  sleep 0.25
done

if kill -0 "$pid" 2>/dev/null; then
  echo "JobScout did not stop within ${stop_timeout}s; sending SIGKILL." >&2
  kill -KILL "$pid"
fi
rm -f "$pid_file"
echo "JobScout stopped."
