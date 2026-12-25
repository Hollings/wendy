"""Offline Docker smoke test for a staged project profile, no user credentials.

Use a local image with Python 3.11+, ssh-keygen, sshd and a wendy user (uid 1000).
Set WENDY_SSH_FIXTURE_IMAGE to override wendy-remote-smoke:local.
"""
import asyncio
import io
import os
import subprocess
import sys
import tarfile
import uuid
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from wendy import controller_ssh  # noqa: E402
from wendy import remote_workspaces as links  # noqa: E402

PREPARE = """
import asyncio, subprocess as s
from pathlib import Path
from wendy import remote_enrollment, remote_workspaces
s.run(['ssh-keygen','-q','-t','ed25519','-N','','-f','/tmp/fixture_host'],check=True)
pin = Path('/tmp/fixture_host.pub').read_text().split()[1]
record = dict(user='wendy',hostname='127.0.0.1',port=2222,host_key=pin,via='fixture')
profile = remote_workspaces.private_root()/'pair-example'/'prepared'
profile.parent.mkdir(mode=0o700)
asyncio.run(remote_enrollment.prepare_profile(profile,'s-0123456789',record))
control = remote_workspaces.private_root()/'control'
control.mkdir()
import os
os.chown(control,1000,1000)
s.run(['install','-d','-o','wendy','-m','700','/home/wendy/.ssh'],check=True)
s.run(['install','-m','600','-o','wendy',str(profile/'identity.pub'),'/home/wendy/.ssh/authorized_keys'],check=True)
s.run(['usermod','-p','*','wendy'],check=True)
s.run(['mkdir','-p','/run/sshd'],check=True)
s.run(['/usr/sbin/sshd','-p','2222','-h','/tmp/fixture_host','-o','ListenAddress=127.0.0.1',
       '-o','PasswordAuthentication=no','-o','UsePAM=no'],check=True)
"""


def docker(*args, **kwargs):
    subprocess.run(['docker', *args], check=True, stdout=subprocess.DEVNULL, timeout=60, **kwargs)


async def main():
    name = 'paired-' + uuid.uuid4().hex[:12]
    base = os.getenv('WENDY_SSH_FIXTURE_IMAGE', 'wendy-remote-smoke:local')
    image = name + ':local'
    bundle = io.BytesIO()
    with tarfile.open(fileobj=bundle, mode='w') as tar:
        paths = ['wendy/' + f + '.py' for f in ('__init__', 'project_sessions', 'tailnet', 'remote_enrollment', 'remote_workspaces')]
        paths += ['deploy/remote/' + f for f in ('connect.sh','client.conf','tailnet.conf')]
        for filename in ['Dockerfile', *paths]:
            data = (f'FROM {base}\nWORKDIR /app\nCOPY . /app\n'.encode() if filename == 'Dockerfile'
                    else (ROOT / filename).read_bytes().replace(b'\r\n', b'\n'))
            info = tarfile.TarInfo(filename)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    with ExitStack() as scope:
        docker('build', '--network=none', '-q', '-t', image, '-', input=bundle.getvalue())
        scope.callback(docker, 'image', 'rm', image)
        docker('volume', 'create', name)
        scope.callback(docker, 'volume', 'rm', name)
        docker('run', '-d', '--name', name, '--network', 'none', '-v', name + ':/run/wendy-links',
               '--entrypoint', 'sleep', image, '240')
        scope.callback(docker, 'rm', '-f', name)
        docker('exec', '-i', name, 'python', '-', input=PREPARE.encode())
        root = links.SOCKET_ROOT
        hook = links.connector_command

        def isolated(*args):
            cmd = hook(*args)
            cmd[cmd.index('bridge')] = 'container:' + name
            return cmd

        async def disconnect(proc, control):
            if proc:
                await proc.wait()

        scope.enter_context(patch.dict(os.environ, WENDY_LINK_VOLUME=name, WENDY_PROJECT_IMAGE=image))
        scope.enter_context(patch.object(links, 'allocate', return_value=root/'control'))
        scope.enter_context(patch.object(links, 'private_root', return_value=root))
        scope.enter_context(patch.object(links, 'connector_command', isolated))
        scope.enter_context(patch.object(links, 'disconnect', disconnect))
        profile = root/'pair-example'/'prepared'
        await links.verify_login(profile, dict(network='direct'))
        grant = dict(network='direct', enrolled=True, endpoint='pair-example/prepared')

        async def direct(action, arg):
            argv = controller_ssh.command(grant, action, arg, root/'control')
            argv[argv.index('bridge')] = 'container:' + name
            return await controller_ssh.execute(argv)

        payload = '/run/wendy-links/control/payload'
        docker('exec', name, 'sh', '-ec', f'printf build > {payload}; chown 1000:1000 {payload}; chmod 600 {payload}')
        assert (result := await direct('put', 'test file.zip')) == (0, ''), result
        assert (result := await direct('run', "cat 'test file.zip'")) == (0, 'build'), result
        docker('exec', name, 'unlink', payload)
        assert (result := await direct('get', 'test file.zip')) == (0, ''), result
        docker('exec', name, 'cmp', '/home/wendy/test file.zip', payload)
        docker('exec', name, 'sh', '-ec', ': > /run/wendy-links/pair-example/prepared/known_hosts')
        assert (await direct('run', 'true'))[0] == 255
        try:
            await links.verify_login(profile, dict(network='direct'))
        except ValueError as error:
            assert 'verification failed' in str(error)
        else:
            raise AssertionError('Unpinned SSH server accepted')
    print('Worker and controller SSH, file round trip and host pin rejection verified. Fixtures removed.')


if __name__ == '__main__':
    asyncio.run(main())
