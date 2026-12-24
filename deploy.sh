#!/usr/bin/env bash
# deploy.sh - Deploy wendy-v2 to production (Orange Pi)
#
# Uses tar+scp (works on Windows/Mac/Linux, no rsync needed).
#
# Usage:
#   ./deploy.sh               # Deploy bot only (most common)
#   ./deploy.sh web            # Deploy web service only
#   ./deploy.sh all            # Deploy both
#   ./deploy.sh --restart-only # Recreate container from the current image (no upload/rebuild;
#                              #   picks up bot.env / sites.env changes, unlike "compose restart")
#   ./deploy.sh --logs         # Tail logs
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Load DEPLOY_HOST from .env if not already set
if [[ -z "${DEPLOY_HOST:-}" && -f "$SCRIPT_DIR/.env" ]]; then
    DEPLOY_HOST=$(grep '^DEPLOY_HOST=' "$SCRIPT_DIR/.env" | cut -d= -f2-)
    # Strip surrounding quotes if the .env value is quoted
    DEPLOY_HOST="${DEPLOY_HOST%\"}"; DEPLOY_HOST="${DEPLOY_HOST#\"}"
    DEPLOY_HOST="${DEPLOY_HOST%\'}"; DEPLOY_HOST="${DEPLOY_HOST#\'}"
fi
SERVER="${DEPLOY_HOST:?Set DEPLOY_HOST in .env or environment}"
REMOTE_DIR="/srv/wendy-v2"
HEALTH_TIMEOUT="${DEPLOY_HEALTH_TIMEOUT:-120}"  # seconds to wait for a service to answer

# Paths under $REMOTE_DIR that belong to the server, not to this checkout.
# A deploy never deletes or replaces them (see deploy/install-tree.sh).
# Exact paths relative to $REMOTE_DIR; wildcards are rejected.
SERVER_ONLY=(
    runtime-releases                    # restore snapshots of targeted releases
    deploy/docker-compose.override.yml  # host compose overlay
    deploy/remote/.env                  # host settings for the SSH overlay
    services/web/board_channels.json    # channels shown on the task board
)

RESTART_ONLY=false
LOGS_ONLY=false
BUILD=true
TARGET="wendy"

for arg in "$@"; do
    case "$arg" in
        --restart-only) RESTART_ONLY=true ;;
        --logs)         LOGS_ONLY=true ;;
        wendy|web|all)  TARGET=$arg ;;
        *)              echo "Usage: $0 [--restart-only|--logs] [wendy|web|all]"; exit 1 ;;
    esac
done

case $TARGET in
    wendy) SERVICES="wendy" ;;
    web)   SERVICES="web" ;;
    all)   SERVICES="wendy web" ;;
esac

remote() { ssh -o ConnectTimeout=15 "$SERVER" "$@"; }

# Run one of this checkout's deploy/ scripts on the server without installing it.
remote_script() {
    local script="$SCRIPT_DIR/deploy/$1"; shift
    remote "sudo bash -s -- $(printf '%q ' "$@")" < "$script"
}

container_of() { case "$1" in wendy) echo wendy ;; web) echo wendy-web ;; esac; }
health_url()   { case "$1" in wendy) echo http://127.0.0.1:8945/health ;; web) echo http://127.0.0.1:8910/health ;; esac; }

# The compose command for one service. Each service is deployed with the files
# its running container was created from (see deploy/compose-files.sh), so the
# SSH overlay and the brain viewer's overlay on wendy-web survive a deploy. The
# retired memory overlay is never included.
compose() { local var="COMPOSE_$1"; echo "${!var}"; }
resolve_compose() {
    local svc files file args
    for svc in $SERVICES; do
        files="$(remote_script compose-files.sh "$(container_of "$svc")" "$REMOTE_DIR")" || return 1
        args=""
        while IFS= read -r file; do
            if [[ -n "$file" ]]; then args+=" -f $(printf '%q' "$file")"; fi
        done <<< "$files"
        [[ -n "$args" ]] || { echo "ERROR: no compose files for $svc"; return 1; }
        printf -v "COMPOSE_$svc" '%s' "sudo docker compose$args"
        echo "    $svc:$args"
    done
}

# Wait for each service to answer its health check, then show its latest log.
# Returns 1 if any service did not come up.
wait_for_services() {
    local svc failed=0
    for svc in $SERVICES; do
        remote_script wait-healthy.sh "$(health_url "$svc")" "$HEALTH_TIMEOUT" || failed=1
        remote "$(compose "$svc") logs --tail=15 $svc"
    done
    return $failed
}

# --- Preflight ---
echo "==> Checking SSH to $SERVER..."
remote "echo 'OK'" || { echo "ERROR: Cannot reach $SERVER"; exit 1; }

echo "==> Compose files..."
resolve_compose || { echo "ERROR: Cannot tell which compose files to deploy with. Nothing was changed."; exit 1; }

if $LOGS_ONLY; then
    # Every service is defined in the base file, so one command can follow them all.
    remote "$(compose "${SERVICES%% *}") logs -f --tail=50 $SERVICES"
    exit 0
fi

if $RESTART_ONLY; then
    echo "==> Recreating $SERVICES from current image (no upload/rebuild)..."
    # "compose restart" reuses the old container and never re-reads env_file,
    # so edits to /srv/secrets/wendy/*.env would silently not apply.
    for svc in $SERVICES; do
        remote "$(compose "$svc") up -d --no-build --force-recreate $svc"
    done
    echo "==> Waiting for health (up to ${HEALTH_TIMEOUT}s each)..."
    wait_for_services || { echo "ERROR: not every service came back healthy; see the log above."; exit 1; }
    exit 0
fi

# --- Check the checkout ---
# Stop before anything is uploaded if a script would not run on the server.
bash "$SCRIPT_DIR/deploy/check-line-endings.sh" "$SCRIPT_DIR"

# --- Backup database ---
BACKUP_DIR="/srv/wendy-backups"
TIMESTAMP="$(date +%Y%m%d_%H%M%S)"

echo "==> Backing up database..."
# Prefer sqlite3 .backup via the running container: the DB is WAL-mode, so a
# raw cp of wendy.db alone misses everything still in the -wal file. Fall back
# to copying db + sidecars if the container isn't running (first deploy).
remote "
    sudo mkdir -p $BACKUP_DIR
    if sudo docker exec wendy sqlite3 /data/wendy/shared/wendy.db \
            \".backup '/data/wendy/shared/.backup_tmp.db'\" 2>/dev/null; then
        sudo docker run --rm -v wendy_data:/data -v $BACKUP_DIR:/backup alpine \
            sh -c 'mv /data/shared/.backup_tmp.db /backup/wendy-${TIMESTAMP}.db'
    else
        sudo docker run --rm -v wendy_data:/data -v $BACKUP_DIR:/backup alpine \
            sh -c 'cp /data/shared/wendy.db /backup/wendy-${TIMESTAMP}.db 2>/dev/null;
                   cp /data/shared/wendy.db-wal /backup/wendy-${TIMESTAMP}.db-wal 2>/dev/null;
                   cp /data/shared/wendy.db-shm /backup/wendy-${TIMESTAMP}.db-shm 2>/dev/null' || true
    fi
    # Clear backups older than a week, but only once this run's backup exists,
    # so there is always at least one to restore from.
    if sudo test -s $BACKUP_DIR/wendy-${TIMESTAMP}.db; then
        sudo find $BACKUP_DIR -name 'wendy-*.db*' -mtime +7 -delete 2>/dev/null || true
    else
        echo '    WARNING: no backup was written this run; older backups were kept.'
    fi
"

# --- Stamp running version ---
# The tarball excludes .git, so the container can't run git. Write the short SHA
# (with a trailing + if the tree is dirty) into a file the bot reads for its
# Discord presence.
SHA="$(git -C "$SCRIPT_DIR" rev-parse --short HEAD 2>/dev/null || true)"
# Dirty = uncommitted CODE changes. Ignore .beads/ (runtime issue-tracker state,
# not deployed code) so it doesn't spuriously mark every deploy as hand-edited.
DIRTY="$(git -C "$SCRIPT_DIR" status --porcelain 2>/dev/null | grep -v '\.beads/' || true)"
if [[ -n "$SHA" && -n "$DIRTY" ]]; then
    SHA="${SHA}+"
fi
echo "${SHA:-unknown}" > "$SCRIPT_DIR/wendy/_version.txt"
echo "    Version: ${SHA:-unknown}"

# --- Package ---
echo "==> Packaging..."
TMP_TAR="/tmp/wendy-v2-deploy-$$.tar.gz"
tar -czf "$TMP_TAR" \
    --exclude='node_modules' \
    --exclude='.git' \
    --exclude='.beads' \
    --exclude='__pycache__' \
    --exclude='.pytest_cache' \
    --exclude='.ruff_cache' \
    --exclude='*.pyc' \
    --exclude='*.egg-info' \
    --exclude='.env' \
    --exclude='.venv' \
    --exclude='venv' \
    --exclude='*.db' \
    --exclude='*.db-journal' \
    --exclude='*.db-wal' \
    --exclude='.DS_Store' \
    --exclude='wendy_secrets.json' \
    --exclude='personal-pack.tar.gz' \
    --exclude='.claude' \
    --exclude='.runtime' \
    -C "$SCRIPT_DIR" .

SIZE=$(du -h "$TMP_TAR" | cut -f1)
echo "    Tarball: $SIZE"

# --- Upload & extract ---
echo "==> Uploading to $SERVER:$REMOTE_DIR..."
scp -o ConnectTimeout=15 "$TMP_TAR" "$SERVER:/tmp/wendy-v2-deploy.tar.gz"
rm -f "$TMP_TAR"

# Extract to a staging dir, then let deploy/install-tree.sh (shipped in the
# tarball) sync it over the live tree in place: files are copied over, and files
# the repo no longer carries are pruned. Nothing is removed wholesale, because:
#   - $REMOTE_DIR/config is bind-mounted read-only into the RUNNING wendy
#     container (/app/config). Removing the directory would yank the mounted
#     inode away -- the live bot loses its system prompt, hooks, and settings
#     until the container is recreated (and a web-only deploy never recreates it).
#   - the SERVER_ONLY paths exist only on the server and must survive every deploy.
KEEP_ON_SERVER="$(printf '%q ' "${SERVER_ONLY[@]}")"  # quoted for the remote shell
remote "
    set -e
    STAGING=$REMOTE_DIR.staging
    sudo rm -rf \$STAGING
    sudo mkdir -p \$STAGING
    sudo tar -xzf /tmp/wendy-v2-deploy.tar.gz -C \$STAGING
    rm -f /tmp/wendy-v2-deploy.tar.gz
    sudo bash \$STAGING/deploy/install-tree.sh \$STAGING $REMOTE_DIR $KEEP_ON_SERVER
    sudo rm -rf \$STAGING
"

# --- Build & start ---
echo "==> Building and restarting $SERVICES..."
for svc in $SERVICES; do
    remote "$(compose "$svc") up -d --build $svc"
done

# --- Verify ---
echo "==> Waiting for health (up to ${HEALTH_TIMEOUT}s each)..."
if ! wait_for_services; then
    echo "ERROR: the new containers are running but not every service is healthy; see the log above."
    exit 1
fi
echo "==> Deploy complete."
