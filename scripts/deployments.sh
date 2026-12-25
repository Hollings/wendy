#!/bin/bash
set -euo pipefail
action=${1:-}
kind=${2:-}
name=${3:-}
usage() {
    echo "Usage: deployments.sh list site|game  OR  deployments.sh archive|restore site|game NAME" >&2
    exit 2
}
[[ $kind == site || $kind == game ]] || usage
path="/api/deployments/$kind"
case "$action" in
    list) [[ $# == 2 ]] || usage; method=GET ;;
    archive|restore)
        [[ $# == 3 && $name =~ ^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$ ]] || usage
        method=POST
        path="$path/$name/$action"
        ;;
    *) usage ;;
esac
: "${WENDY_API_TOKEN:?Deployment management requires a Wendy controller session}"
printf 'Authorization: Bearer %s\n' "$WENDY_API_TOKEN" |
    curl --silent --show-error --fail-with-body -X "$method" -H @- "${WENDY_PROXY_URL:-http://localhost:${WENDY_PROXY_PORT:-8945}}$path"
