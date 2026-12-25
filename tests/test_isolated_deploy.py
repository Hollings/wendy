"""Provisioning tests run without logging in or launching a bot."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from scripts import installation as deploy

SPACE = "did:plc:isolated"
CHANNEL = f"chat=at:space/{SPACE}/social.colibri.beta.channel.text/test"


@pytest.fixture(autouse=True)
def separate_checkout(tmp_path, monkeypatch):
    # CI can place pytest's temporary tree under the actual checkout. Treat the
    # fake checkout and profile directories as siblings as they are in production.
    monkeypatch.setattr(deploy, "ROOT", tmp_path / "checkout")


def provision(directory):
    deploy.initialize(directory, "demo", SPACE, [CHANNEL])
    return directory


def test_real_cli_init():
    # Running scripts/installation.py directly puts scripts/ ahead of stdlib.
    # In particular, scripts/secrets.py shadows the secrets module.
    script = deploy.COMPOSE.parents[2] / "scripts/installation.py"
    with tempfile.TemporaryDirectory() as parent:
        profile = Path(parent) / "demo"
        args = [sys.executable, str(script), "init", str(profile), "--name", "demo",
                "--space", SPACE, "--channel", CHANNEL]
        subprocess.run(args, check=True, capture_output=True)
        assert (profile / "project").read_text().startswith("wendy-isolated-demo-")


def test_init_creates_no_shared_identity_or_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("COLIBRI_PASSWORD", "from-parent")
    first = provision(tmp_path / "first")
    second = provision(tmp_path / "second")
    assert (first / "project").read_text() != (second / "project").read_text()
    assert json.loads((first / "credentials.json").read_text()) == dict.fromkeys(deploy.REQUIRED, "")
    if os.name == "posix":
        assert not first.stat().st_mode & 0o077
        assert not (first / "credentials.json").stat().st_mode & 0o077
    with pytest.raises(FileExistsError):
        provision(first)
    with pytest.raises(ValueError, match="outside"):
        deploy.profile_path(deploy.ROOT / ".runtime/unsafe")
    with pytest.raises(ValueError, match="channel"):
        deploy.initialize(tmp_path / "third", "demo", "did:plc:other", [CHANNEL])
    assert not (tmp_path / "third").exists()


def test_up_only_passes_explicit_installation_secrets(tmp_path, monkeypatch):
    folder = provision(tmp_path / "demo")
    for key in ("COMPOSE_FILE", "COMPOSE_PROJECT_NAME", "COMPOSE_ENV_FILES", "DISCORD_TOKEN",
                "CLAUDE_CODE_OAUTH_TOKEN", "WENDY_DB_PATH", "COLIBRI_PASSWORD", "COLIBRI_SERVICE"):
        monkeypatch.setenv(key, "from-parent")
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ValueError, match="COLIBRI_IDENTIFIER"):
        deploy.compose(folder, "up")
    creds = {key: "new-$ecret" for key in deploy.REQUIRED}
    target = folder / "credentials.json"
    target.write_text(json.dumps({**creds, "DISCORD_TOKEN": "secret"}))
    with pytest.raises(ValueError, match="Unexpected credentials"):
        deploy.compose(folder, "up")
    run.assert_not_called()
    target.write_text(json.dumps(creds))
    for action in deploy.COMMANDS:
        assert deploy.compose(folder, action) == 0
        args = run.call_args.args[0]
        env = run.call_args.kwargs["env"]
        assert "from-parent" not in env.values()
        assert env["COMPOSE_DISABLE_ENV_FILE"] == "1"
        assert env["WENDY_PROJECT"] == (folder / "project").read_text().strip()
        assert args[:6] == ["docker", "compose", "-p", env["WENDY_PROJECT"], "-f", str(deploy.COMPOSE)]
        assert "new-$ecret" not in " ".join(args)
        assert {k: env[k] for k in deploy.REQUIRED if k in env} == (creds if action == "up" else {})
    assert "--volumes" not in deploy.COMMANDS["down"]


def test_login_only_passes_password_via_stdin(tmp_path, monkeypatch):
    folder = provision(tmp_path / "auth")
    values = dict(COLIBRI_IDENTIFIER="bot.example", COLIBRI_PASSWORD="legacy", CLAUDE_CODE_OAUTH_TOKEN="model")
    (folder / "credentials.json").write_text(json.dumps(values))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    prompt = Mock(return_value="hidden-password")
    monkeypatch.setattr(deploy.getpass, "getpass", prompt)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=b"running"))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ValueError, match="Stop"):
        deploy.compose(folder, "login")
    prompt.assert_not_called()
    run.return_value.stdout = b""
    assert deploy.compose(folder, "login") == 0
    args, opts = run.call_args
    assert opts["input"] == b"hidden-password"
    assert "hidden-password" not in str(args) + str(opts["env"])
    assert opts["env"]["COLIBRI_IDENTIFIER"] == "bot.example"
    assert not {"COLIBRI_PASSWORD", "CLAUDE_CODE_OAUTH_TOKEN"} & opts["env"].keys()


def test_compose_exposes_only_one_readonly_manifest_and_private_volumes():
    config = yaml.safe_load(deploy.COMPOSE.read_text())
    assert set(config) == {"name", "services", "volumes"}
    assert set(config["services"]) == {"bot"}
    service = config["services"]["bot"]
    assert not ({"ports", "env_file", "network_mode", "container_name", "privileged", "networks"} & service.keys())
    assert config["volumes"] == {"data": None, "sessions": None, "connector": None}
    bind, *volumes = service["volumes"]
    env = service["environment"]
    assert bind["target"] == env["WENDY_INSTALLATION_FILE"] == "/etc/wendy/installation.json"
    assert bind["type"] == "bind" and bind["read_only"] and not bind["bind"]["create_host_path"]
    assert bind["source"].endswith("/installation.json")
    assert set(volumes) == {f"data:{env['WENDY_BASE_DIR']}", f"sessions:{env['CLAUDE_CONFIG_DIR']}",
                            f"connector:{env['COLIBRI_STORE_DIR']}"}
    assert {key for key, value in env.items() if value is None} == set(deploy.REQUIRED + deploy.OPTIONAL)
    assert env["WENDY_CACHE_PROXY"] == env["WENDY_CHATGPT_FALLBACK"] == "0"


def test_build_context_is_allowlisted():
    dockerfile = deploy.COMPOSE.parent / "Dockerfile"
    ignore = dockerfile.with_suffix(".dockerignore").read_text().splitlines()
    assert next(line for line in ignore if not line.startswith("#")) == "**"
    assert {line for line in ignore if line.startswith("!")} == {
        "!requirements.txt", "!wendy/**/*.py", "!memory_protocol/__init__.py",
        "!bin/msg", "!bin/msgs", "!bin/react", "!bin/history-search", "!bin/wake",
        "!services/colibri/package.json", "!services/colibri/package-lock.json",
        "!services/colibri/host.mjs", "!services/colibri/connector.mjs",
    }
    assert "COPY . " not in dockerfile.read_text()


def test_compose_resolves_independent_projects_without_a_daemon(tmp_path, monkeypatch):
    if not shutil.which("docker") or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("Docker Compose CLI unavailable")
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "production")
    monkeypatch.setenv("DISCORD_TOKEN", "from-parent")
    monkeypatch.setenv("COLIBRI_PASSWORD", "from-parent")
    monkeypatch.setitem(deploy.COMMANDS, "check", ["config", "--format", "json"])
    run = subprocess.run
    results = []

    def render(args, **kwargs):
        assert args[-3:] == ["config", "--format", "json"]
        result = run(args, capture_output=True, **kwargs)
        assert result.returncode == 0, result.stderr
        assert b"from-parent" not in result.stdout
        results.append(json.loads(result.stdout))
        return result

    monkeypatch.setattr(subprocess, "run", render)
    for name in ("first", "second"):
        folder = provision(tmp_path / name)
        deploy.compose(folder, "check")
        config = results[-1]
        assert config["name"] == (folder / "project").read_text().strip()
        binds = [v for v in config["services"]["bot"]["volumes"] if v["type"] == "bind"]
        assert len(binds) == 1 and Path(binds[0]["source"]) == folder / "installation.json"
    for kind in ("networks", "volumes"):
        names = [{v["name"] for v in cfg[kind].values()} for cfg in results]
        assert names[0] and names[0].isdisjoint(names[1])
