"""Exercise real installer file updates in disposable homes with stubbed SSH and HTTPS."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / 'deploy' / 'remote'
KEY = 'ssh-ed25519 ' + 'A'*68
PUBLIC = KEY + ' wendy-s-0123456789'
ORIGINAL = b'previous-key no trailing newline'


@pytest.mark.parametrize('success', [False, True])
def test_unix_installer(tmp_path, success):
    shell = shutil.which('sh') if os.name != 'nt' else 'C:/Program Files/Git/bin/bash.exe'
    if not shell or not Path(shell).exists():
        pytest.skip('No shell available')
    folder = tmp_path / '.ssh'
    folder.mkdir()
    keys = folder / 'authorized_keys'
    keys.write_bytes(ORIGINAL)
    (tmp_path / 'host.pub').write_text(KEY + ' bad@comment\n', newline='\n')
    text = (ROOT / 'setup.sh').read_text().replace('key=/etc/ssh/ssh_host_ed25519_key.pub', 'key=./host.pub')
    assert 'key=./host.pub' in text
    harness = """
HOME=$(pwd)
id() { if [ "$1" = -u ]; then echo 1000; else echo TestUser; fi; }
hostname() { echo music; }
tailscale() { echo 100.99.1.2; }
curl() {
    payload=$(cat)
    case "$*" in
        */prepare)
            expected=$(printf '%s\\n' token TestUser 100.99.1.2 ssh-ed25519 "$PIN")
            [ "$payload" = "$expected" ] || exit 4
            printf '%s\\n' "$RECEIPT" "$PUBLIC";;
        */finish)
            [ "$payload" = "$RECEIPT" ] || exit 5
            grep -qF "$PUBLIC" .ssh/authorized_keys || exit 6
            echo "$ANSWER";;
    esac
}
"""
    source = tmp_path / 'installer.sh'
    source.write_text(harness + text, newline='\n')
    result = subprocess.run([shell, str(source)], cwd=tmp_path, capture_output=True, input=b'token\n',
                            env=dict(os.environ, RECEIPT='c'*64, PUBLIC=PUBLIC, PIN='A'*68,
                                     ANSWER='OK' if success else 'ERROR fixture'), timeout=20)
    assert result.returncode == (0 if success else 1), result.stderr
    assert keys.read_bytes() == ORIGINAL + (b'\n' + PUBLIC.encode() + b'\n' if success else b'')
    assert (b'Connected' if success else b'ERROR fixture') in result.stdout + result.stderr


@pytest.mark.parametrize('success', [False, True])
def test_powershell_installer(tmp_path, success):
    shell = shutil.which('pwsh') or shutil.which('powershell')
    if not shell:
        pytest.skip('No PowerShell available')
    folder = tmp_path / '.ssh'
    folder.mkdir()
    keys = folder / 'authorized_keys'
    keys.write_bytes(ORIGINAL)
    text = (ROOT / 'setup.ps1').read_text()
    # Redirect all machine-specific probes, keep actual file and HTTPS response handling.
    text = text[:text.index('if ((Get-Service')] + """
$parts = @('ssh-ed25519',('A'*68),'bad@comment')
$admin = $false
""" + text[text.index('if ($admin)'):]
    text = text.replace("Join-Path $HOME '.ssh\\authorized_keys'", "Join-Path (Get-Location) '.ssh/authorized_keys'")
    assert '$HOME' not in text and 'Get-Service' not in text
    preamble = """
$ErrorActionPreference = 'Stop'
$env:ProgramFiles = (Get-Location).Path
$env:USERNAME = 'TestUser'
$env:COMPUTERNAME = 'TestPC'
function Invoke-WebRequest {
    param($Uri,$Body)
    $data = [Text.Encoding]::UTF8.GetString($Body)
    if ($Uri.EndsWith('/prepare')) {
        if ($data -cne (@('token','TestUser','TestPC','ssh-ed25519',('A'*68)) -join "`n")) { throw 'Bad payload' }
        return @{Content = ('c'*64) + "`n" + $env:PUBLIC_KEY}
    }
    if ($data -cne ('c'*64)) { throw 'Bad receipt' }
    if (-not ([IO.File]::ReadAllText((Resolve-Path '.ssh/authorized_keys'))).Contains($env:PUBLIC_KEY)) {
        throw 'Key missing during verification'
    }
    return @{Content = $env:ANSWER}
}
"""
    source = tmp_path / 'installer.ps1'
    source.write_text(preamble + '& {\n' + text + "\n} 'token'\n")
    result = subprocess.run([shell, '-NoProfile', '-NonInteractive', '-File', str(source)],
                            env=dict(os.environ, PUBLIC_KEY=PUBLIC, ANSWER='OK' if success else 'ERROR fixture'),
                            cwd=tmp_path, capture_output=True, timeout=20)
    assert result.returncode == (0 if success else 1), result.stderr
    assert keys.read_bytes() == ORIGINAL + (b'\r\n' + PUBLIC.encode() + b'\r\n' if success else b'')
    assert (b'Connected' if success else b'ERROR fixture') in result.stdout + result.stderr
