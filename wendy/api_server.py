"""Turn-scoped conversation tools. Installations opt into additional routes."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime

from aiohttp import web

from . import config as _config
from . import inbox, media, task_auth
from .beads import BeadsError
from .config import (
    MAX_MESSAGE_LIMIT,
    SYNTHETIC_ID_THRESHOLD,
)
from .deploy_proxy import handle_deploy_game, handle_deploy_site, handle_deployment_management, handle_game_logs
from .environment import configure, preferences
from .paths import SHARED_DIR, WENDY_BASE, find_attachments_for_message
from .platforms import Gateway, OutboundChannel
from .profiles import Tool
from .state import state as state_manager
from .transcript import format_message
from .turns import TurnPhase, TurnStore, current_turn

_LOG = logging.getLogger(__name__)


_TASK_RUNNER = web.AppKey("task_runner", object)
_GATEWAY = web.AppKey("gateway", Gateway)
_request_gateway: ContextVar[Gateway | None] = ContextVar("request_gateway", default=None)


def _active_job(channel_id: int):
    gateway = _request_gateway.get()
    return gateway.active_jobs.get(channel_id) if gateway is not None else None


def _is_enrichment_active(channel_id: int) -> bool:
    job = _active_job(channel_id)
    return bool(job and job.is_enrichment)


def _state():
    gateway = _request_gateway.get()
    return gateway.state if gateway is not None else state_manager


def get_channel_name(channel_id: int) -> str | None:
    gateway = _request_gateway.get()
    cfg = gateway.configs.get(channel_id) if gateway else None
    if cfg:
        return cfg.get("_folder") or cfg.get("name")
    return _state().get_thread_folder(channel_id)


def check_for_new_messages(channel_id: int) -> list[dict]:
    """Inspect pending messages without consuming them, including local files."""
    gateway = _request_gateway.get()
    messages = _state().check_for_new_messages(
        channel_id,
        bot_user_id=gateway.bot_id if gateway else _config.WENDY_BOT_ID,
        synthetic_id_threshold=SYNTHETIC_ID_THRESHOLD,
        max_limit=MAX_MESSAGE_LIMIT,
    )
    if messages:
        channel_name = get_channel_name(channel_id)
        for m in messages:
            if m.get("content") and not m.get("attachment_urls"):
                continue
            paths = find_attachments_for_message(m["message_id"], channel_name)
            if paths:
                m["attachments"] = paths
    return messages


# ---------------------------------------------------------------------------
# Route handlers
# ---------------------------------------------------------------------------


def _parse_channel_id(body: dict) -> tuple[int | None, web.Response | None]:
    """Extract and validate ``channel_id`` from a JSON body.

    Returns ``(channel_id, None)`` on success or ``(None, error_response)``
    on failure.
    """
    raw = body.get("channel_id")
    if not raw:
        return None, web.json_response({"error": "channel_id required"}, status=400)
    try:
        return int(raw), None
    except (TypeError, ValueError):
        return None, web.json_response({"error": "Invalid channel_id"}, status=400)


async def _execute_batch_actions(actions: list[dict], channel: OutboundChannel, channel_id: int) -> web.Response:
    """Validate the entire batch before any external side effects."""
    prepared = []
    try:
        for i, action in enumerate(actions):
            if not isinstance(action, dict):
                return web.json_response({"error": f"Action {i}: expected an object"}, status=400)
            kind = action.get("type")
            try:
                if kind == "send_message":
                    prepared.append(channel.prepare_send(action))
                elif (kind == "add_reaction" and isinstance(action.get("emoji"), str) and action["emoji"]
                      and str(action.get("message_id", "")).isdigit()):
                    prepared.append(channel.prepare_reaction(int(action["message_id"]), action["emoji"]))
                else:
                    raise ValueError("invalid action")
            except ValueError as exc:
                return web.json_response({"error": f"Action {i}: {exc}"}, status=400)
        return await _run_batch_actions(actions, prepared, channel, channel_id)
    finally:
        for item in prepared:
            for file in _send_files(item):
                file.close()


async def _run_batch_actions(actions, prepared, channel, channel_id):
    results: list[dict] = []
    for i, action in enumerate(actions):
        if not _owns_turn(channel_id):
            return web.json_response({'error': 'Turn ended; inspect completed actions before retrying',
                                      'results': results}, status=409)
        if action["type"] == "send_message":
            try:
                sent_msg = await _send_recorded(channel, channel_id, prepared[i])
            except Exception:
                return web.json_response({'error': 'Send outcome uncertain; inspect recent history before retrying',
                                          'results': results, 'uncertain_action': i}, status=502)
            results.append({
                "action": i, "type": "send_message", "success": True,
                "message_id": sent_msg.id, "content": sent_msg.content or "",
            })
        else:
            try:
                async with asyncio.timeout(30):
                    await channel.react(lambda: _owns_turn(channel_id), **prepared[i])
                results.append({'action': i, 'type': 'add_reaction', 'success': True})
            except Exception as e:
                results.append({'action': i, 'type': 'add_reaction', 'error': str(e)})

    return web.json_response({'success': True, 'results': results,
                              'unread_pending': bool(check_for_new_messages(channel_id))})


def _send_files(kwargs):
    return kwargs.get('files', []) + ([kwargs['file']] if kwargs.get('file') else [])


def _owns_turn(channel_id):
    turn_id = current_turn.get()
    if turn_id is None:  # Non-generation internal callers / legacy test fixtures.
        return _request_gateway.get() is None
    job = _active_job(channel_id)
    return job is not None and job.turn_id == turn_id and job.phase == TurnPhase.RUNNING


async def _send_recorded(channel, channel_id, kwargs):
    if not _owns_turn(channel_id):
        raise RuntimeError('Conversation turn has ended')
    turn_id = current_turn.get()
    store = TurnStore(_state())
    job = _active_job(channel_id) if turn_id else None
    send_id = None
    if turn_id:
        preview = str(kwargs.get('content') or '')
        preview += ''.join(f' [file: {f.filename}]' for f in _send_files(kwargs))
        send_id = store.intent(turn_id, channel_id, preview)
    task = asyncio.current_task()
    if job:
        job.pending_sends.add(task)
    try:
        async with asyncio.timeout(30):
            sent_msg = await channel.send(**kwargs)
        if send_id:
            store.sent(send_id, sent_msg.id)
        return sent_msg
    except BaseException:
        if send_id:
            store.uncertain(send_id)
        raise
    finally:
        if job:
            job.pending_sends.discard(task)


async def handle_send_message(request: web.Request) -> web.Response:
    """POST /api/send_message -- send a message (or batch) through this gateway."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    channel_id, err_resp = _parse_channel_id(body)
    if err_resp is not None:
        return err_resp

    if _is_enrichment_active(channel_id):
        return web.json_response(
            {"error": "send_message is blocked during lunch break. This is personal time -- no chat."},
            status=403,
        )

    # Interrupt system: surface unseen messages before allowing a send.
    if not body.get("force", False):
        new_messages = check_for_new_messages(channel_id)
        if new_messages:
            return web.json_response({
                "error": (
                    "Send blocked: new messages arrived since your last check. "
                    "No messages were fetched or marked read. Use msgs when you choose "
                    "to read them, or msg --force to send without reading them."
                ),
                "unread_pending": True,
                "guidance": (
                    "Prefer sending ONE message that responds to all users at once, "
                    "rather than one message per person. Edit your reply to address everyone, then retry. "
                    "IMPORTANT: Do NOT mention this to users. No references to 'catching duplicates', "
                    "'interrupts', 'warnings', or anything about internal systems. Just naturally respond to everyone."
                ),
            })

    gateway = _request_gateway.get()
    if gateway is None:
        return web.json_response({"error": "Bot not ready"}, status=503)
    channel = gateway.get_outbound(channel_id)
    if channel is None:
        return web.json_response({"error": f"Channel {channel_id} not found"}, status=404)

    # Batch mode
    actions = body.get("actions")
    if actions is not None:
        if not isinstance(actions, list) or not actions:
            return web.json_response({"error": "Expected a nonempty list of actions"}, status=400)
        return await _execute_batch_actions(actions, channel, channel_id)

    try:
        kwargs = channel.prepare_send(body)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)

    try:
        sent_msg = await _send_recorded(channel, channel_id, kwargs)
    except Exception:
        _LOG.exception('Message send failed or has an uncertain outcome')
        return web.json_response({'error': 'Send outcome uncertain; inspect recent history before retrying'}, status=502)
    finally:
        for file in _send_files(kwargs):
            file.close()
    resp_body: dict = {
        "success": True,
        "message": "Message sent",
        "message_id": sent_msg.id,
        "content": sent_msg.content or "",
        "unread_pending": bool(check_for_new_messages(channel_id)),
    }
    if sent_msg.attachments:
        resp_body["attachments"] = sent_msg.attachments
    return web.json_response(resp_body)


async def handle_check_messages(request: web.Request) -> web.Response:
    """GET /api/check_messages/{channel_id} -- fetch recent messages.

    Query parameters:
        limit         -- max messages to return (default 10, capped by MAX_MESSAGE_LIMIT)
        all_messages  -- ``true`` to ignore the last-seen watermark
        count         -- override *limit* and ignore last-seen (fetch latest N)
        peek          -- ``true`` to read WITHOUT advancing the seen cursor or
                         marking synthetics delivered (a true non-destructive read)

    A normal unread (non-peek) read advances the per-channel seen cursor and marks the
    synthetic messages it returns as *delivered* rather than deleting them.  The
    orchestrator deletes delivered synthetics only when the turn completes, and
    un-marks them if the turn fails -- so a mid-turn crash never loses them.
    Explicit count/all_messages history inspections never consume the inbox.
    """
    try:
        channel_id = int(request.match_info["channel_id"])
    except (KeyError, ValueError):
        return web.json_response({"error": "Invalid channel_id"}, status=400)

    if _is_enrichment_active(channel_id):
        return web.json_response(
            {"error": "check_messages is blocked during lunch break. This is personal time -- no chat."},
            status=403,
        )

    try:
        limit = min(int(request.query.get("limit", "10")), MAX_MESSAGE_LIMIT)
        count_param = request.query.get("count")
        count = min(int(count_param), MAX_MESSAGE_LIMIT) if count_param else None
    except ValueError:
        return web.json_response({"error": "limit and count must be integers"}, status=400)
    if limit < 1 or (count is not None and count < 1):
        return web.json_response({"error": "count and limit must be positive"}, status=400)
    if any(key in request.query for key in ("history", "author", "search", "since", "id", "files", "context")):
        try:
            page = await asyncio.to_thread(inbox.history_page, _state(), channel_id,
                                           get_channel_name(channel_id), dict(request.query), count)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(page)
    all_messages = request.query.get("all_messages", "").lower() == "true"
    peek = request.query.get("peek", "").lower() == "true"

    try:
        page = inbox.read_page(_state(), channel_id, get_channel_name(channel_id),
                               limit=limit, count=count, all_messages=all_messages, peek=peek)
    except Exception:
        return _inbox_error(channel_id)
    if not page["messages"] and not peek and count is None and not all_messages:
        scope = task_auth.lookup(request.headers.get('Authorization', '').removeprefix('Bearer '))
        if scope and scope.get('automatic_attachment_recheck'):
            # Repeat fallback image-only deliveries once, without moving the cursor.
            messages = scope.pop('automatic_attachment_recheck')
            page["messages"] = list(messages.values())[-limit:]
    return web.json_response(page)


def _inbox_error(channel_id: int) -> web.Response:
    _LOG.exception("Error reading messages for channel %s", channel_id)
    return web.json_response({"error": "Inbox read failed; retry the request."}, status=503)


async def handle_emojis(request: web.Request) -> web.Response:
    """GET /api/emojis -- list custom server emojis.

    Query parameters:
        search -- case-insensitive substring filter on emoji name
    """
    emoji_cache = SHARED_DIR / "emojis.json"
    if not emoji_cache.exists():
        return web.json_response({"custom": []})

    try:
        emojis = json.loads(emoji_cache.read_text())
    except (json.JSONDecodeError, OSError):
        return web.json_response({"custom": []})

    search = request.query.get("search")
    if search:
        term = search.lower()
        emojis = [e for e in emojis if term in e.get("name", "").lower()]

    return web.json_response({"custom": emojis})


# ---------------------------------------------------------------------------
# Usage tracking
# ---------------------------------------------------------------------------

USAGE_DATA_FILE = WENDY_BASE / "usage_data.json"
USAGE_FORCE_CHECK_FILE = WENDY_BASE / "usage_force_check"


async def handle_usage(request: web.Request) -> web.Response:
    """GET /api/usage -- return Claude Code usage stats from the cached JSON file."""
    if not USAGE_DATA_FILE.exists():
        return web.json_response({"error": "Usage data not available yet"}, status=404)
    try:
        data = json.loads(USAGE_DATA_FILE.read_text())
        week_all = data.get("week_all_percent", 0)
        week_sonnet = data.get("week_sonnet_percent", 0)
        updated = data.get("updated_at", "unknown")
        data["message"] = (
            f"Claude Code Usage (as of {updated}):\n"
            f"- Weekly (all models): {week_all}%\n"
            f"- Weekly (Sonnet only): {week_sonnet}%"
        )
        return web.json_response(data)
    except Exception as e:
        _LOG.error("usage error: %s", e)
        return web.json_response({"error": "Failed to read usage data"}, status=500)


async def handle_usage_refresh(request: web.Request) -> web.Response:
    """POST /api/usage/refresh -- create a marker file to trigger an immediate usage check."""
    try:
        USAGE_FORCE_CHECK_FILE.touch()
        return web.json_response({"success": True, "message": "Usage refresh requested. Check back in ~30s."})
    except Exception as e:
        _LOG.error("usage refresh error: %s", e)
        return web.json_response({"error": "Internal server error"}, status=500)


async def handle_health(request: web.Request) -> web.Response:
    """GET /health -- simple liveness probe."""
    health = {"status": "ok"}
    if runner := request.app.get(_TASK_RUNNER):
        health["tasks"] = runner.status
    return web.json_response(health)


# ---------------------------------------------------------------------------
# Self-wake scheduling
# ---------------------------------------------------------------------------


async def handle_schedule_wake(request: web.Request) -> web.Response:
    """POST /api/schedule_wake -- schedule a delayed self-wake for a channel."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)

    if not isinstance(data, dict):
        return web.json_response({"error": "expected a JSON object"}, status=400)
    try:
        cid = int(data["channel_id"])
    except (KeyError, TypeError, ValueError):
        return web.json_response({"error": "channel_id required"}, status=400)
    action = data.get("action", "schedule")
    if action == "list":
        return web.json_response({"wakes": _state().list_wakes(cid)})
    name = data.get("name", "default")
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name):
        return web.json_response({"error": "name must be 1 to 64 letters, digits, underscores or hyphens"}, status=400)
    if action == "cancel":
        return web.json_response({"cancelled": _state().cancel_wake(cid, name)})
    delay = data.get("delay_seconds")
    recurring = data.get("recurring", False)
    message = data.get("message", "")
    if (action != "schedule" or type(delay) is not int or not 10 <= delay <= 86400
            or type(recurring) is not bool or not isinstance(message, str) or not message.strip()):
        return web.json_response({"error": "expected a schedule with a message and delay of 10 to 86400 seconds"}, status=400)
    due = int(time.time()) + delay
    _state().set_wake(cid, name, message, due, delay if recurring else None)
    return web.json_response({"success": True, "wake_time": datetime.fromtimestamp(due, UTC).isoformat()})


# ---------------------------------------------------------------------------
# Application factory and server startup
# ---------------------------------------------------------------------------


@web.middleware
async def controller_capability(request: web.Request, handler):
    token = request.headers.get('Authorization', '').removeprefix('Bearer ')
    protected = ('/api/send_message', '/api/check_messages/', '/api/deploy_site', '/api/deploy_game',
                 '/api/deployments/', '/api/schedule_wake', '/api/environment', '/api/message_delivery',
                 '/api/controller/ssh', '/api/analyze_media')
    if any(request.path.startswith(path) for path in protected):
        scope = task_auth.lookup(request.headers.get('Authorization', '').removeprefix('Bearer '))
        if not scope:
            return web.json_response({'error': 'Controller capability is missing, expired, or inactive; this session cannot use this endpoint.'}, status=403)
        if scope.get('role') != 'controller':
            return web.json_response({'error': 'This endpoint requires a Wendy controller capability.'}, status=403)
        channels = [request.match_info.get('channel_id')]
        if request.path in (
            '/api/send_message', '/api/schedule_wake', '/api/environment', '/api/message_delivery'
        ) or (request.content_type == 'application/json' and request.can_read_body):
            try:
                body = await request.json()
            except ValueError:
                return web.json_response({'error': 'Invalid JSON'}, status=400)
            if not isinstance(body, dict):
                return web.json_response({'error': 'Expected a JSON object'}, status=400)
            channels.append(body.get('channel_id'))
        if any(cid is not None and str(cid) != str(scope['channel_id']) for cid in channels):
            return web.json_response({'error': 'Capability belongs to another conversation'}, status=403)
    # Recheck after parsing the request body (an await can overlap an interrupt).
    scope = task_auth.lookup(token)
    if scope and scope.get('role') == 'controller':
        turn_id = scope.get('turn_id')
        context = current_turn.set(turn_id)
        binding = _request_gateway.set(request.app.get(_GATEWAY))
        try:
            if not _owns_turn(scope['channel_id']):
                return web.json_response({'error': 'Conversation turn has ended'}, status=409)
            return await handler(request)
        finally:
            _request_gateway.reset(binding)
            current_turn.reset(context)
    if any(request.path.startswith(path) for path in protected):
        return web.json_response({'error': 'Controller capability has ended'}, status=403)
    return await handler(request)


async def handle_environment(request: web.Request) -> web.Response:
    scope = task_auth.lookup(request.headers.get('Authorization', '').removeprefix('Bearer '))
    channel_id = scope['channel_id']
    try:
        body = await request.json()
        command = body.get('command', 'status')
        current = (preferences(_state(), channel_id) if command == 'status' else
                   configure(_state(), channel_id, command, body.get('value')))
    except (ValueError, AttributeError) as exc:
        return web.json_response({'error': str(exc)}, status=400)
    return web.json_response({'environment': current, 'scope': 'this conversation only',
                              'instructions': 'Message delivery changes at the next hook boundary; client changes apply after this turn.'})


async def handle_message_delivery(request: web.Request) -> web.Response:
    scope = task_auth.lookup(request.headers.get('Authorization', '').removeprefix('Bearer '))
    channel_id = scope['channel_id']
    if _is_enrichment_active(channel_id):
        return web.json_response({})
    body = await request.json()
    if not isinstance(body, dict):
        return web.json_response({'error': 'Expected an object'}, status=400)
    if body.get('ack'):
        staged = scope.get('automatic_delivery')
        if not staged or staged['id'] != body['ack']:
            return web.json_response({'error': 'Unknown delivery'}, status=400)
        try:
            inbox.acknowledge(_state(), channel_id, staged['messages'])
        except Exception:
            _LOG.exception("Cannot acknowledge delivery in channel %s", channel_id)
            return web.json_response({"error": "Delivery not acknowledged. Retry."}, status=503)
        scope.pop('automatic_delivery', None)
        if scope.get('provider') in ('chatgpt-fallback', 'chatgpt-trial'):
            attachments = {
                message['message_id']: {
                    **message,
                    'already_delivered': True,
                    'attachment_note': ('This attachment-only message was delivered automatically earlier in this turn. '
                                        + (message.get('attachment_note') or 'Inspect the listed file with Read when applicable.')),
                }
                for message in staged['messages']
                if not (message.get('content') or '').strip()
                and (message.get('attachments') or message.get('attachment_urls'))
            }
            if attachments:
                scope.setdefault('automatic_attachment_recheck', {}).update(attachments)
        job = _active_job(channel_id)
        if job is not None:
            job.new_message_pending = bool(check_for_new_messages(channel_id))
        return web.json_response({'acknowledged': True})
    hook = body.get('hook')
    if hook not in ('UserPromptSubmit', 'PostToolUse', 'Stop'):
        return web.json_response({'error': 'Unknown delivery boundary'}, status=400)
    automatic = preferences(_state(), channel_id)['messages'] == 'auto'
    if not automatic:
        scope.pop('automatic_delivery', None)
    if hook == 'Stop' and not automatic:
        return web.json_response({})  # Manual mode may deliberately leave messages unread.
    pending = check_for_new_messages(channel_id)
    staged = scope.get('automatic_delivery') if automatic else None
    if staged:
        return web.json_response({'observation': staged['observation'], 'delivery_id': staged['id']})
    # One late tool-boundary hint. Never wake an idle model or displace inbox data.
    clock = scope.get('turn_clock')
    if hook == 'PostToolUse' and not pending and clock:
        started, limit = clock
        left = limit - (time.monotonic() - started)
        if 0 < left <= min(300, limit / 10):
            scope.pop('turn_clock')
            return web.json_response({'observation': f'[Turn deadline in about {max(1, int(left))}s. '
                                      'Save unfinished work if needed.]'})
    if automatic and (pending or hook == 'UserPromptSubmit'):
        try:
            delivered = inbox.read_page(_state(), channel_id, get_channel_name(channel_id),
                                        limit=MAX_MESSAGE_LIMIT, peek=True)
        except Exception:
            return _inbox_error(channel_id)
        if not delivered['messages']:
            return web.json_response({})
        observation = 'Automatic message delivery:\n' + '\n'.join(format_message(m) for m in delivered['messages'])
        staged = {'id': str(uuid.uuid4()), 'messages': delivered['messages'], 'observation': observation}
        scope['automatic_delivery'] = staged
        return web.json_response({'observation': observation, 'delivery_id': staged['id']})
    elif pending:
        revision = tuple(m['message_id'] for m in pending)
        if scope.get('delivery_notice') == revision:
            return web.json_response({})
        scope['delivery_notice'] = revision
        observation = 'Unread messages are waiting. Use msgs if you choose to read them; no contents have been delivered.'
    else:
        return web.json_response({})
    # This turn has been notified. A genuinely later arrival sets pending again.
    job = _active_job(channel_id)
    if job is not None:
        job.new_message_pending = False
    return web.json_response({'observation': observation})


def _controller_guard(request: web.Request):
    token = request.headers.get('Authorization', '').removeprefix('Bearer ')
    scope = task_auth.lookup(token)
    if not scope or scope.get('role') != 'controller':
        raise web.HTTPForbidden()

    def authorized():
        return task_auth.lookup(token) is scope and _owns_turn(scope['channel_id'])

    return scope, authorized


async def handle_analyze_media(request: web.Request) -> web.Response:
    _, authorized = _controller_guard(request)
    return await media.handle(request, authorized)


async def handle_controller_ssh(request: web.Request) -> web.Response:
    from . import controller_ssh

    scope, authorized = _controller_guard(request)
    return await controller_ssh.handle(request, request.app[_TASK_RUNNER], scope, authorized)


async def handle_tasks(request: web.Request) -> web.Response:
    from .tasks import ControllerNotReady

    scope = task_auth.lookup(request.headers.get('Authorization', '').removeprefix('Bearer '))
    if not scope:
        return web.json_response({'error': 'Missing or expired task capability'}, status=403)
    runner = request.app.get(_TASK_RUNNER)
    if runner is None:
        return web.json_response({'error': 'Task controller unavailable'}, status=503)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError('Request must be a JSON object')
        if scope.get('provider') == 'chatgpt-fallback' and body.get('command') in ('start', 'resume', 'retry', 'model'):
            from . import project_sessions
            project_command = (body['command'] == 'start'
                               and body.get('model') in (*project_sessions.CHATGPT, *project_sessions.CHATGPT.values()))
            if body['command'] in ('resume', 'retry') and body.get('task_id') and scope.get('queue'):
                task = runner.store.find(scope['queue'], body['task_id'])
                project_command = bool(project_sessions.for_task(runner.store.conn, task['key']))
            if not project_command:
                return web.json_response({'error': 'Claude workers are paused until its usage allowance resets'}, status=409)
        return web.json_response(await runner.command(scope, body))
    except (ValueError, KeyError, TypeError) as exc:
        return web.json_response({'error': str(exc)}, status=400)
    except ControllerNotReady as exc:
        return web.json_response({'error': str(exc)}, status=503)
    except (BeadsError, TimeoutError, OSError) as exc:
        return web.json_response({'error': str(exc), 'instruction': 'Inspect wtask list before retrying an uncertain creation.'}, status=503)


def create_app(gateway: Gateway | None = None, *, tools: frozenset[Tool] | None = None, task_runner=None) -> web.Application:
    """Expose only configured tools. The choice of transport grants no permissions."""
    if gateway is not None:
        if tools is not None:
            raise ValueError("Use the installation profile to select tools")
        tools = gateway.profile.tools
    elif tools is None:
        tools = frozenset()
    app = web.Application(client_max_size=30 * 1024 * 1024, middlewares=[controller_capability])
    if gateway is not None:
        app[_GATEWAY] = gateway
    app.router.add_post("/api/send_message", handle_send_message)
    app.router.add_get("/api/check_messages/{channel_id}", handle_check_messages)
    app.router.add_get("/health", handle_health)
    if task_runner is not None:
        app[_TASK_RUNNER] = task_runner
        app.router.add_post("/api/tasks", handle_tasks)
        app.router.add_post("/api/controller/ssh", handle_controller_ssh)
    if Tool.ENVIRONMENT in tools:
        app.router.add_post("/api/environment", handle_environment)
        app.router.add_post("/api/message_delivery", handle_message_delivery)
    if Tool.EMOJIS in tools:
        app.router.add_get("/api/emojis", handle_emojis)
    if Tool.DEPLOYMENTS in tools:
        app.router.add_get("/api/deployments/{kind:site|game}", handle_deployment_management)
        app.router.add_post("/api/deployments/{kind:site|game}/{name}/{action:archive|restore}", handle_deployment_management)
        app.router.add_post("/api/deploy_site", handle_deploy_site)
        app.router.add_post("/api/deploy_game", handle_deploy_game)
        app.router.add_get("/api/game_logs/{name}", handle_game_logs)
    if Tool.MEDIA in tools:
        media.register(app, handle_analyze_media)
    if Tool.USAGE in tools:
        app.router.add_get("/api/usage", handle_usage)
        app.router.add_post("/api/usage/refresh", handle_usage_refresh)
    if Tool.WAKES in tools:
        app.router.add_post("/api/schedule_wake", handle_schedule_wake)
    return app


async def start_server(port: int, gateway: Gateway, *, task_runner=None) -> web.AppRunner:
    app = create_app(gateway, task_runner=task_runner)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    _LOG.info("API server listening on port %d", port)
    return runner
