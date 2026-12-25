"""Live OpenSSH smoke test on a loopback-only, disposable Docker network.

Run from the repository root with python -m tests.remote_workspace_smoke or
python tests/remote_workspace_smoke.py. No real credentials, bot or model used.
"""
import io
import json
import os
import subprocess
import sys
import tarfile
import uuid
from contextlib import ExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from wendy import remote_workspaces as links  # noqa: E402

DOCKERFILE = """FROM python:3.12-slim
RUN apt-get update -qq && apt-get install -y --no-install-recommends openssh-client openssh-server rsync netcat-openbsd nodejs >/dev/null && useradd --uid 1000 -m wendy && mkdir -p /run/sshd
COPY deploy/remote/ssh_config /etc/ssh/ssh_config.d/01-wendy-remote.conf
COPY deploy/remote/connect.sh /app/deploy/remote/connect.sh
COPY deploy/remote/*.conf /app/deploy/remote/
COPY services/chatgpt-fallback/*.mjs /app/
"""

# Both sides are fixtures. Generate a new identity and pin the server's key
# inside the private test volumes. No private material leaves Docker.
FIXTURE = """
set -eu
mkdir -p /home/wendy/.ssh /run/wendy-links/attempt
ssh-keygen -q -t ed25519 -N '' -f /target/identity
ssh-keygen -q -t ed25519 -N '' -f /tmp/host
ssh-keygen -q -t ed25519 -N '' -f /tmp/gateway
ssh-keygen -q -t ed25519 -N '' -f /route/jump
cp /route/jump.pub /home/wendy/.ssh/jump.pub
printf 'gateway ' >/route/known_hosts
cat /tmp/gateway.pub >>/route/known_hosts
cat >/route/config <<'EOF'
Host wendy-remote
    ProxyJump gateway
Host gateway
    User wendy
    HostName 127.0.0.1
    Port 2222
    HostKeyAlias gateway
    IdentityFile /route/jump
    ProxyCommand /usr/bin/nc %h %p
EOF
cp /target/identity.pub /home/wendy/.ssh/authorized_keys
printf '127.0.0.1 ' >/target/known_hosts
cat /tmp/host.pub >>/target/known_hosts
printf 'Host wendy-remote\\n  User wendy\\n  HostName 127.0.0.1\\n' >/target/config
chown -R 1000:1000 /target /route /home/wendy/.ssh /run/wendy-links/attempt
usermod -p '*' wendy
/usr/sbin/sshd -p 2222 -h /tmp/gateway -o ListenAddress=127.0.0.1 -o PasswordAuthentication=no -o UsePAM=no -o PidFile=/run/gateway.pid -o AuthorizedKeysFile=.ssh/jump.pub
exec /usr/sbin/sshd -D -e -h /tmp/host -o ListenAddress=127.0.0.1 -o PasswordAuthentication=no -o UsePAM=no -o PermitRootLogin=no
"""


def docker(*args, **kwargs):
    return subprocess.run(['docker', *args], check=True, stdout=subprocess.PIPE, **kwargs).stdout


def build(image):
    context = io.BytesIO()
    with tarfile.open(fileobj=context, mode='w') as tar:
        files = ['deploy/remote/connect.sh', 'deploy/remote/ssh_config', 'deploy/remote/client.conf', 'deploy/remote/tailnet.conf',
                 'services/chatgpt-fallback/worker-tools.mjs', 'services/chatgpt-fallback/tools.mjs']
        for name in ['Dockerfile', *files]:
            data = DOCKERFILE.encode() if name == 'Dockerfile' else (ROOT / name).read_bytes().replace(b'\r\n', b'\n')
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
    docker('build', '-q', '-t', image, '-', input=context.getvalue(), timeout=240)


def smoke():
    tag = 'wendy-smoke-' + uuid.uuid4().hex[:10]
    image = tag + ':test'
    volume, keys = tag + '-links', tag + '-keys'
    os.environ['WENDY_LINK_VOLUME'] = volume
    directory = links.SOCKET_ROOT / 'attempt'
    with ExitStack() as cleanup:
        build(image)
        cleanup.callback(docker, 'image', 'rm', image)
        route = tag + '-route'
        for name in (volume, keys, route):
            docker('volume', 'create', name)
            cleanup.callback(docker, 'volume', 'rm', name)
        docker('run', '-d', '--name', tag, '--network', 'none', '-v', keys + ':/target', '-v', route + ':/route',
               '-v', volume + ':/run/wendy-links', image, 'sh', '-ec', FIXTURE)
        cleanup.callback(docker, 'rm', '-f', tag)
        docker('exec', tag, 'sh', '-ec', 'for i in $(seq 1 50); do test ! -f /run/sshd.pid || exit 0; sleep .1; done; exit 1')
        grant = dict(network='direct', endpoint='fixture')
        cmd = links.connector_command(grant, directory, image)
        cmd[cmd.index('bridge')] = 'container:' + tag
        cmd[cmd.index('--mount')+1] = f'type=volume,src={keys},dst=/target,readonly'
        worker = ['run', '--rm', '-i', '--network', 'none', '--read-only', '--user', '1000:1000',
                  '--cap-drop=ALL', '--security-opt=no-new-privileges', '--tmpfs', '/tmp:rw,nosuid',
                  '--mount', links.socket_mount(directory, readonly=True), '-w', '/tmp', '-e', 'WENDY_REMOTE=1',
                  image, 'timeout', '35', 'node', '/app/worker-tools.mjs']

        def run(command):
            data = json.dumps(dict(name='Bash', args=dict(command=command))).encode() + b'\n'
            with subprocess.Popen(['docker', *worker], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as peer:
                greeting = json.loads(peer.stdout.readline())
                peer.stdin.write(data)
                peer.stdin.flush()
                reply = peer.stdout.readline()
                peer.stdin.close()
                assert peer.wait(timeout=8) == 0
                return [greeting, json.loads(reply)] if reply else [greeting]

        link = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        try:
            hello, result = run(
                'set -eu; test ! -e /target/identity; test ! -e /data/wendy/secrets.py; '
                'ssh wendy-remote "id -un"; printf test > hello; scp hello wendy-remote:sample; '
                'rsync wendy-remote:sample returned; cmp hello returned; echo transferred')
            assert hello == dict(ready=True, remote=True), hello
            assert result['success'], result
            assert result['data']['exit_code'] == 0 and 'transferred' in result['data']['output'], result
            print('SSH, SCP, rsync, isolated tools and pinned host passed', flush=True)
            docker('run', '--rm', '--network', 'none', image, 'sh', '-ec',
                   'test ! -e /run/wendy-link/master && ! ssh wendy-remote true')
        finally:
            link.stdin.close()
            link.wait(timeout=12)
        docker('exec', tag, 'sh', '-ec', 'test ! -S /run/wendy-links/attempt/master || ! ssh -S /run/wendy-links/attempt/master -O check wendy-remote; unlink /run/wendy-links/attempt/master 2>/dev/null || true')
        hop = cmd.copy()
        hop[hop.index('--entrypoint'):hop.index('--entrypoint')] = ['--mount', f'type=volume,src={route},dst=/route,readonly']
        hop[-1] = 'tailnet'
        with subprocess.Popen(hop, stdin=subprocess.PIPE) as link:
            try:
                hello, result = run('test ! -e /route/jump && ssh wendy-remote "cat sample"')
                assert hello['ready'] and result['data']['output'].strip() == 'test', result
                print('ProxyJump via independent ProxyCommand and separate host pins passed', flush=True)
            finally:
                link.stdin.close()
                link.wait(timeout=10)
        docker('exec', tag, 'sh', '-ec', ': > /route/known_hosts')
        with subprocess.Popen(hop, stdin=subprocess.PIPE) as denied:
            assert denied.wait(timeout=16) != 0
        docker('exec', tag, 'sh', '-ec', ': > /target/known_hosts')
        with subprocess.Popen(cmd, stdin=subprocess.PIPE) as denied:
            assert denied.wait(timeout=16) != 0
        assert run('echo should-not-run') == [dict(ready=False, remote=True)]
        print('EOF cleanup, local isolation and untrusted host rejection passed', flush=True)


if __name__ == '__main__':
    smoke()
