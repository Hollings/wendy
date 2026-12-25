"""Display the same Discord transcript in tools, automatic delivery and handoffs."""
from datetime import datetime
from zoneinfo import ZoneInfo

SYNTHETIC_THRESHOLD = 9_000_000_000_000_000_000  # synthetic/context messages

# Display timestamps in Pacific time so Wendy matches her users' local clock
# instead of reading raw UTC (the container's system TZ). DST-aware: %Z shows
# PST in winter, PDT in summer.
DISPLAY_TZ = ZoneInfo("America/Los_Angeles")


def format_message(m: dict, *, preview: bool = False) -> str:
    msg_id = m.get("message_id", "")
    is_synthetic = isinstance(msg_id, int) and msg_id >= SYNTHETIC_THRESHOLD
    try:
        ts = int(m.get("timestamp", 0))
    except (TypeError, ValueError):
        ts = 0
    time_str = datetime.fromtimestamp(ts, tz=DISPLAY_TZ).strftime("%Y-%m-%d %H:%M %Z") if ts else "??:??"
    author = " ".join((m.get("author") or "?").splitlines())
    content = (m.get("content") or "").strip()
    attachments = m.get("attachments", [])

    # Synthetic system messages have meaningless 9e18-range IDs; label instead.
    if is_synthetic:
        return f"[{time_str}] {author} (system): {content}"

    if preview and len(content) > 600:
        content = content[:600] + f"... [full text: msgs --id {msg_id}]"
    if not content and (attachments or m.get("attachment_urls")):
        content = "[attachment only]"
    content = content.replace("\n", "\n  ")
    reply = m.get("reply_to")
    if reply:
        reply_author = reply.get("author", "?")
        reply_content = " ".join((reply.get("content") or "").split())
        if len(reply_content) > 80:
            reply_content = reply_content[:77] + "..."
        if reply.get("message_id"):
            reply_author += f" #{reply['message_id']}"
        lines = [f"[{time_str}] {author} (id:{msg_id}) [replying to {reply_author}: {reply_content}]: {content}"]
    else:
        lines = [f"[{time_str}] {author} (id:{msg_id}): {content}"]
    for att in attachments:
        lines.append(f"  attachment: {att}")
    for url in m.get('attachment_urls', []):
        lines.append(f"  attachment URL (local download unavailable): {url}")
    if m.get('attachment_note'):
        lines.append('  ' + m['attachment_note'])
    if m.get("match"):
        lines[0] = "> " + lines[0]
    return "\n".join(lines)
