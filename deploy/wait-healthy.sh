#!/usr/bin/env bash
# Wait until a health endpoint answers with success.
#
# Usage: wait-healthy.sh URL [TIMEOUT_SECONDS] [INTERVAL_SECONDS]
#
# Exits 0 as soon as URL returns a 2xx response, 1 when TIMEOUT_SECONDS
# (default 120) pass without one. The bot needs about 20 seconds to come up,
# so a single check right after a restart reports a healthy deploy as down.
#
# Runs on the server. deploy.sh pipes it over ssh.
set -euo pipefail

[[ $# -ge 1 ]] || { echo "usage: wait-healthy.sh URL [TIMEOUT_SECONDS] [INTERVAL_SECONDS]" >&2; exit 2; }
url=$1
timeout=${2:-120}
interval=${3:-2}
[[ $timeout =~ ^[0-9]+$ && $interval =~ ^[0-9]+$ ]] || { echo "wait-healthy: times must be whole seconds" >&2; exit 2; }

SECONDS=0
while true; do
    if curl -sf -m 5 -o /dev/null "$url"; then
        echo "    $url: OK after ${SECONDS}s"
        exit 0
    fi
    if (( SECONDS >= timeout )); then
        echo "    $url: NOT RESPONDING after ${SECONDS}s" >&2
        exit 1
    fi
    sleep "$interval"
done
