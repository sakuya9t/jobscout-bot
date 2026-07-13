#!/usr/bin/env bash
# Restart JobScout, forwarding any serve options to start.sh.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

"$root/stop.sh"
exec "$root/start.sh" "$@"
