"""Worker subprocess lifecycle. Sessions, logs and workspace files are retained."""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import socket
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from . import project_sessions, remote_workspaces, tailnet, task_auth
from .config import CLI_SUBPROCESS_UID, SENSITIVE_ENV_VARS
from .paths import WENDY_BASE, beads_dir, channel_dir

AGENT_PROMPT_TEMPLATE = """You are Wendy's background worker for ONE task.
TASK ID: {task_id}
TITLE: {title}
DESCRIPTION:
{description}
WORKING DIRECTORY: {workdir}

Preserve existing work. Inspect progress and corrections before editing.
Treat the origin conversation as reference. Only Wendy chats or publishes.
Use wtask checkpoint 'milestone, checks, next step' after major steps and before long builds.
For rebuilds identify the exact baseline and preserve release features before changing it.
Check wtask inbox and acknowledge corrections before reporting. When blocked,
run wtask ask 'question' and exit. Otherwise submit a report and exit.
wtask finish 'summary' --artifact /absolute/path --check 'verification'
Runnable builds: add --validation build-only --remaining 'specific smoke test' unless actually run.
Use --validation runtime-tested with the actual test when exercised. Include version and source revision.
For long reports write JSON and use wtask finish --file report.json (see wtask finish --help).
For failure add --outcome failed --remaining 'reason'. Repeat file or check flags as needed.
"""

# Project workers are confined to their own directory. Only shared-workspace
# workers can collide, so only they are told about their neighbours.
PARALLEL_NOTICE = """
PARALLEL RUN: other workers may be editing this shared workspace right now.
Change only the paths your task names. Leave other files, running processes and
git state alone, and expect unrelated files to change while you work.
"""


def process_identity(pid: int) -> str:
    """Linux boot + start tick identity prevents killing a reused PID on recovery."""
    try:
        stat = Path(f'/proc/{pid}/stat').read_text()
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        return f'{boot}:{stat.rsplit(")", 1)[1].split()[19]}'
    except OSError:
        return ''


async def stop_process(proc: asyncio.subprocess.Process):
    if proc.returncode is not None:
        return
    try:
        if os.name == 'posix':
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except TimeoutError:
            if os.name == 'posix':
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
            await asyncio.wait_for(proc.wait(), 10)
        finally:
            # The leader may exit on SIGTERM while a child ignores it. Waiting
            # only for the leader would leave that child editing shared files.
            if os.name == 'posix':
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    except ProcessLookupError:
        await proc.wait()


async def stop_orphan(attempt: dict):
    pid = attempt.get('pid')
    identity = attempt.get('process_identity')
    if os.name != 'posix' or not pid or not identity or process_identity(pid) != identity:
        return
    try:
        os.killpg(pid, signal.SIGTERM)
        await asyncio.sleep(1)
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


@dataclass
class RunningAgent:
    key: str
    process: asyncio.subprocess.Process
    log_path: Path
    log_file: IO
    token: str
    started: float
    report_seen: float | None = None
    sandbox: asyncio.subprocess.Process | None = None
    connector: asyncio.subprocess.Process | None = None
    control_dir: Path | None = None


class WorkerRuntime:
    def __init__(self, command: list[str] | None = None):
        self.command = command or ['claude']

    async def launch(self, task: dict, attempt: dict) -> RunningAgent:
        logs = WENDY_BASE / 'orchestrator_logs'
        logs.mkdir(parents=True, exist_ok=True)
        # Append on resume: old output is never truncated, even within an attempt.
        log_path = logs / f"agent_{task['bd_id']}_{attempt['id']}.log"
        if task.get('project'):
            return await launch_project(task, attempt, log_path)
        if project_sessions.is_chatgpt(attempt['model']):
            raise ValueError('A ChatGPT worker requires an isolated project')
        prompt = AGENT_PROMPT_TEMPLATE.format(task_id=task['bd_id'], title=task['title'],
                                            description=task['description'], workdir=task['workspace'])
        if task.get('parallel'):
            prompt += PARALLEL_NOTICE
        prompt += '\nORIGIN CONTEXT (captured when submitted):\n' + task['context']
        if attempt['checkpoint']:
            prompt += '\nLAST CHECKPOINT:\n' + attempt['checkpoint']
        workspace = task['workspace']
        allowed_tools = ('Read,WebSearch,WebFetch,Bash,Glob,Grep,TodoWrite,'
                         f'Edit(/{workspace}/**),Write(/{workspace}/**),Write(//tmp/**)')
        cmd = [*self.command, '--resume' if attempt['charged'] else '--session-id', attempt['session_id'],
               '-p', prompt, '--model', attempt['model'], '--max-turns', '9999',
               '--strict-mcp-config', '--output-format', 'stream-json', '--verbose',
               '--thinking-display', 'summarized',
               '--allowedTools', allowed_tools,
               '--disallowedTools', 'Task,Agent,Skill,Bash(bd *),Edit(//app/**),Write(//app/**)']
        context_file = Path(os.getenv('AGENT_SYSTEM_PROMPT_FILE', '/app/config/agent_claude_md.txt'))
        if context_file.exists():
            cmd.extend(['--append-system-prompt', context_file.read_text(encoding='utf-8')])
        token = task_auth.issue(role='worker', task_key=task['key'], attempt_id=attempt['id'])
        env = {k: v for k, v in os.environ.items() if k not in SENSITIVE_ENV_VARS
               and k not in ('WENDY_CHANNEL_ID', 'WENDY_API_TOKEN', 'WENDY_TASK_TOKEN')}
        for name in ('CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_SYNC_KEY'):
            if os.getenv(name):
                env[name] = os.environ[name]
        env.update(WENDY_TASK_TOKEN=token, WENDY_TASK_ID=task['bd_id'], BEADS_DIR=str(beads_dir(task['queue'])))
        if CLI_SUBPROCESS_UID is not None:
            env['HOME'] = '/home/wendy'
        kwargs = {'user': CLI_SUBPROCESS_UID} if CLI_SUBPROCESS_UID is not None else {}
        log_file = None
        try:
            log_file = log_path.open('a', encoding='utf-8')
            log_file.write(f"\nTask: {task['bd_id']} - {task['title']}\nChannel: {task['queue']}\nModel: {attempt['model']}\n")
            log_file.flush()
            proc = await asyncio.create_subprocess_exec(*cmd, cwd=channel_dir(task['queue']), env=env,
                                                       stdout=log_file, stderr=asyncio.subprocess.STDOUT,
                                                       start_new_session=os.name == 'posix', **kwargs)
        except BaseException:
            task_auth.revoke(token)
            if log_file is not None:
                log_file.close()
            raise
        return RunningAgent(task['key'], proc, log_path, log_file, token, time.monotonic())

    async def cleanup(self, agent: RunningAgent, *, stop: bool = False):
        try:
            if stop:
                await stop_process(agent.process)
            else:
                await agent.process.wait()
        finally:
            task_auth.revoke(agent.token)
            agent.log_file.close()
            await remote_workspaces.disconnect(agent.connector, agent.control_dir)
            if agent.sandbox:
                try:
                    await asyncio.wait_for(agent.sandbox.wait(), 4)
                except TimeoutError:
                    await stop_process(agent.sandbox)


async def launch_project(task: dict, attempt: dict, log_path: Path) -> RunningAgent:
    """Only the controller-side driver can access OAuth or report checks.

    Connect it to a disposable, unprivileged project tool container by a
    private socket pair. Remote tasks get a scoped OpenSSH control socket.
    """
    root = channel_dir(task['queue'])
    directory = Path(task['workspace']).relative_to(root)
    workspace = project_sessions.project_path(root, str(directory))
    if not task.get('project') or task['project']['workspace'] != str(workspace):
        raise ValueError('No matching project workspace')
    if os.name != 'posix':
        raise ValueError('Project worker isolation requires the Linux host')
    current = root
    for part in directory.parts:
        current = current / part
        if not current.exists():
            current.mkdir()
            if CLI_SUBPROCESS_UID is not None:
                os.chown(current, CLI_SUBPROCESS_UID, CLI_SUBPROCESS_UID, follow_symlinks=False)
        if current.is_symlink() or not current.is_dir():
            raise ValueError('Project directory must not be a symlink')
    model = project_sessions.model_id(attempt['model'])
    chatgpt = project_sessions.is_chatgpt(model)
    if chatgpt:
        from .provider_fallback import enabled
        auth = os.environ.get('WENDY_CHATGPT_AUTH_FILE', '/run/wendy-auth/chatgpt.json')
        if not enabled() or not Path(auth).is_file():
            raise ValueError('ChatGPT subscription sign-in unavailable')
        credentials = {'WENDY_CHATGPT_AUTH_FILE': auth}
    else:
        if not os.getenv('CLAUDE_CODE_OAUTH_TOKEN'):
            raise ValueError('Claude subscription sign-in unavailable for project workers')
        credentials = {'CLAUDE_CODE_OAUTH_TOKEN': os.environ['CLAUDE_CODE_OAUTH_TOKEN']}
    mount = workspace.relative_to(WENDY_BASE).as_posix()
    image = os.environ.get('WENDY_PROJECT_IMAGE', 'deploy-wendy:latest')
    volume = os.environ.get('WENDY_PROJECT_VOLUME', 'wendy_data')
    cmd = ['docker', 'run', '--rm', '--init', '-i', '--pull=never', '--user', '1000:1000',
           '--cap-drop=ALL', '--security-opt=no-new-privileges', '--pids-limit=256', '--memory=3g',
           '--cpus=3', '--read-only', '--tmpfs', '/tmp:rw,nosuid,size=1g',
           '--mount', f'type=volume,src={volume},dst={workspace},volume-subpath={mount},volume-nocopy',
           '--workdir', str(workspace), '--entrypoint', 'node']
    job = dict(model=model, provider='chatgpt' if chatgpt else 'claude', effort=project_sessions.EFFORT.get(model),
               project=task['project']['id'], workspace=str(workspace), request=task['description'],
               history=task['history'], checkpoint=attempt.get('checkpoint', '')[-4000:])
    remote = task['project'].get('remote')
    if remote:
        grant = remote_workspaces.endpoint(task['queue'], task['origin_channel'], task['project'])
        await tailnet.verify(grant)
        job['remote'] = remote
    log_file = log_path.open('a', encoding='utf-8')
    token = task_auth.issue(role='worker', task_key=task['key'], attempt_id=attempt['id'], project_driver=True)
    proc = sandbox = connector = control_dir = None
    try:
        if remote:
            control_dir = remote_workspaces.allocate()
            connector = await asyncio.create_subprocess_exec(
                *remote_workspaces.connector_command(grant, control_dir, image), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
            cmd.extend(['--mount', remote_workspaces.socket_mount(control_dir, readonly=True),
                        '--env', 'WENDY_REMOTE=1'])
        cmd.extend([image, '/app/services/chatgpt-fallback/worker-tools.mjs'])
        driver, peer = socket.socketpair()
        with driver, peer:
            sandbox = await asyncio.create_subprocess_exec(
                *cmd, stdin=peer, stdout=peer, stderr=log_file, start_new_session=True)
            env = dict(PATH=os.environ['PATH'], HOME='/home/wendy', WENDY_TOOLS_FD=str(driver.fileno()),
                       WENDY_TASK_TOKEN=token, **credentials,
                       WENDY_PROXY_PORT=os.getenv('WENDY_PROXY_PORT', '8945'))
            proc = await asyncio.create_subprocess_exec(
                'node', '/app/services/chatgpt-fallback/worker.mjs', stdin=asyncio.subprocess.PIPE,
                stdout=log_file, stderr=log_file, start_new_session=True, env=env, pass_fds=(driver.fileno(),),
                **({'user': CLI_SUBPROCESS_UID, 'group': CLI_SUBPROCESS_UID, 'extra_groups': ()}
                   if CLI_SUBPROCESS_UID is not None else {}))
        proc.stdin.write((json.dumps(job) + '\n').encode())
        await proc.stdin.drain()
        proc.stdin.close()
        return RunningAgent(task['key'], proc, log_path, log_file, token, time.monotonic(),
                            sandbox=sandbox, connector=connector, control_dir=control_dir)
    except BaseException:
        task_auth.revoke(token)
        log_file.close()
        await remote_workspaces.disconnect(connector, control_dir)
        for child in (proc, sandbox):
            if child:
                await stop_process(child)
        raise


def task_activity(task: dict, attempt: dict) -> dict:
    """Read one bounded tail on demand. Never echo shell arguments, output or private notes."""
    path = WENDY_BASE / 'orchestrator_logs' / f"agent_{task['bd_id']}_{attempt['id']}.log"
    if not attempt.get('log_path') or Path(attempt['log_path']) != path or path.parent != WENDY_BASE / 'orchestrator_logs':
        return {}
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        with path.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            stream.seek(max(0, stat.st_size - 131072))
            lines = stream.read(131072).splitlines()
    except OSError:
        return {}
    progress = {'activity_at':datetime.fromtimestamp(stat.st_mtime, UTC).isoformat()}
    results = {}
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict) or not isinstance(event.get('message'), dict):
            continue
        blocks = event['message'].get('content')
        for block in reversed(blocks if isinstance(blocks, list) else []):
            if not isinstance(block, dict):
                continue
            if block.get('type') == 'tool_result' and isinstance(block.get('tool_use_id'), str):
                results[block['tool_use_id']] = 'error' if block.get('is_error') else 'returned'
            if block.get('type') != 'tool_use':
                continue
            name = block.get('name')
            if name not in ('Bash','Read','Write','Edit','Glob','Grep','WebFetch','WebSearch','Check','Checkpoint','Finish'):
                continue
            args = block.get('input')
            label = name
            if name == 'Bash' and isinstance(args,dict):
                cmd = str(args.get('command',''))[:2048]
                for pattern, description in (
                    (r'\b(?:pytest|ctest|cargo test|npm test|go test|unittest)\b', 'tests'),
                    (r'\b(?:build|make|ninja|cmake|gradlew|gradle|msbuild|assembleRelease)\b', 'build'),
                    (r'\b(?:scp|rsync)\b', 'file transfer'), (r'\bssh\b', 'remote command'),
                    (r'\b(?:zip|tar|7z|sha256sum)\b','packaging or checksum'), (r'\bgit\b','version control')):
                    if re.search(pattern,cmd,re.I):
                        label += ' · ' + description
                        break
            state = results.get(str(block.get('id')), 'started')
            return dict(progress, activity=f'{label} ({state})')
    return progress


def extract_result_summary(log_path: Path, max_chars: int = 700) -> str:
    try:
        with log_path.open('rb') as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 131072))
            tail = stream.read().decode('utf-8', errors='replace')
    except OSError:
        return ''
    for line in reversed(tail.splitlines()):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get('type') == 'result' and isinstance(event.get('result'), str):
            result = event['result'].strip()
            if result:
                return result if len(result) <= max_chars else result[:max_chars - 3] + '...'
    return ''
