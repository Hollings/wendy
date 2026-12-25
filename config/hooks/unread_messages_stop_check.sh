#!/bin/bash
# Stop hook: state-driven unread-message reminder.
#
# Reads QUEUE STATE from SQLite -- it does NOT parse the transcript. If Wendy is
# about to finish her turn while real, non-bot messages remain unread (newer than
# the channel's seen cursor), block ONCE asking her to run `msgs` and respond.
#
# Fires only when:
#   - stop_hook_active is false (prevents infinite loops)
#   - WENDY_CHANNEL_ID is set and the DB exists
#   - there is >= 1 unread real (non-bot, non-command) message
#
# Fails open (exits 0, never blocks) on any missing dependency or error so it can
# never wedge a turn.

INPUT=$(cat)

STOP_HOOK_ACTIVE=$(echo "$INPUT" | jq -r '.stop_hook_active // false' 2>/dev/null)
if [ "$STOP_HOOK_ACTIVE" = "true" ]; then
  exit 0
fi

CHANNEL_ID="$WENDY_CHANNEL_ID"
# Must be a bare integer; bail otherwise (defensive against an unset/odd value).
if ! [[ "$CHANNEL_ID" =~ ^[0-9]+$ ]]; then
  exit 0
fi

# Lunch mode: check_messages is 403-blocked during enrichment, so demanding
# `msgs` here would give contradictory orders. Skip.
if [ "${WENDY_ENRICHMENT:-}" = "1" ]; then
  exit 0
fi

DB="${WENDY_DB_PATH:-/data/wendy/shared/wendy.db}"
if [ ! -f "$DB" ]; then
  exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
  exit 0
fi

BOT_ID="${WENDY_BOT_USER_ID:-0}"
if ! [[ "$BOT_ID" =~ ^[0-9]+$ ]]; then
  BOT_ID=0
fi
# Use the same command/opt-out rule as Discord and the conversation inbox.
# Read-only: a missing watermark means no meaningful unread queue yet.
COUNT=$(PYTHONPATH="/app${PYTHONPATH:+:$PYTHONPATH}" python3 - "$DB" "$CHANNEL_ID" "$BOT_ID" 2>/dev/null <<'PY'
import sqlite3
import sys
from pathlib import Path
from wendy.message_routing import ignores_conversation

db_path, channel_id, bot_id = sys.argv[1:]
with sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro', uri=True) as conn:
    conn.create_function('ignores_conversation', 1, ignores_conversation, deterministic=True)
    cursor = conn.execute('SELECT last_message_id FROM channel_last_seen WHERE channel_id=?', (channel_id,)).fetchone()
    count = conn.execute('''
        SELECT COUNT(*) FROM message_history
        WHERE channel_id=? AND message_id < 9000000000000000000
          AND message_id > ? AND author_id != ? AND NOT ignores_conversation(content)
    ''', (channel_id, cursor[0], bot_id)).fetchone()[0] if cursor else 0
    print(count)
PY
)

if ! [[ "$COUNT" =~ ^[0-9]+$ ]]; then
  exit 0
fi

if [ "$COUNT" -gt 0 ]; then
  jq -n --arg n "$COUNT" '{
    decision: "block",
    reason: ("UNREAD MESSAGES: you have " + $n + " unread message(s) in this channel. Run `msgs` to read them and respond before you finish. Do NOT mention this check to users.")
  }'
else
  exit 0
fi
