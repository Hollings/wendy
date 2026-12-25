#!/usr/bin/env bash
# Wendy's SessionEnd and PreCompact hook. Keep the upload off the hook's hot path.

# The sync service runs on the bot's own host, and the bot uses host networking.
url=${CLAUDE_SYNC_URL:-http://127.0.0.1:8960}
machine=${CLAUDE_MACHINE_ID:-wendy-bot}
[ -n "${CLAUDE_SYNC_KEY:-}" ] || exit 0

input=$(cat)
session=$(jq -r '.session_id // empty' <<<"$input") || exit 0
transcript=$(jq -r '.transcript_path // empty' <<<"$input") || exit 0
[[ $session =~ ^[a-zA-Z0-9_-]{1,64}$ ]] || exit 0
[ -n "$transcript" ] || exit 0
transcript="${transcript/#\~/$HOME}"
[ -f "$transcript" ] || exit 0

upload() {
    local state="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/.sync-state"
    local lock fingerprint last_saved retry_at status
    umask 077
    mkdir -p "$state" || return
    exec {lock}>"$state/$session.lock" || return
    # If a final hook arrives during a pre-compaction upload, let it check
    # whether there is a newer transcript after the upload finishes.
    flock -w 185 "$lock" || return

    last_saved=$(cat "$state/$session.saved" 2>/dev/null)
    fingerprint=$(stat -c '%s:%y' -- "$transcript") || return
    [ "$fingerprint" != "$last_saved" ] || return
    retry_at=$(cat "$state/$session.retry" 2>/dev/null)
    if [[ $retry_at =~ ^[0-9]+$ ]] && (( $(date +%s) < retry_at )); then
        return
    fi

    if status=$(CLAUDE_SYNC_URL="$url" CLAUDE_MACHINE_ID="$machine" \
        python3 -B /app/config/claude-sync/sync_delta.py "$session" "$transcript") && [ "$status" = 200 ]; then
        # Record the fingerprint from the start of the upload. A file that
        # grew during transmission still needs to sync on a later hook.
        printf '%s\n' "$fingerprint" > "$state/$session.saved"
        if [ -f "$state/$session.error" ]; then
            : > "$state/$session.error"
        fi
    else
        # Only a later hook retries. Avoid a burst of hooks immediately
        # repeating the same verification after a failure.
        printf '%s %s\n' "$(date -u +%FT%TZ)" "${status:-0}" > "$state/$session.error"
        printf '%s\n' "$(( $(date +%s) + 300 ))" > "$state/$session.retry"
    fi
}

upload </dev/null >/dev/null 2>&1 &
exit 0
