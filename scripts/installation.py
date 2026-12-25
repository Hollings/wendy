"""Provision or operate one isolated Wendy project. See docs/isolated-installations.md."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from wendy.installation import Installation  # noqa: E402

COMPOSE = ROOT / "deploy/isolated/compose.yaml"
REQUIRED = ("COLIBRI_IDENTIFIER", "CLAUDE_CODE_OAUTH_TOKEN")
OPTIONAL = ("COLIBRI_SERVICE",)
COMMANDS = {
    "check": ["config", "--quiet"],
    "verify": ["run", "--rm", "--no-deps", "--build", "bot", "--check"],
    "up": ["up", "--build", "--force-recreate", "--detach"],
    "ps": ["ps"],
    "logs": ["logs", "--tail", "100"],
    "down": ["down"],
}


def profile_path(path: Path) -> Path:
    path = path.expanduser().resolve()
    if path.is_relative_to(ROOT):
        raise ValueError("Choose a new installation directory outside the source checkout")
    return path


def initialize(path: Path, name: str, space: str, channels: list[str]) -> None:
    records = []
    for pair in channels:
        label, _, uri = pair.partition("=")
        if not uri:
            raise ValueError("Pass each --channel as name=at:space/...")
        records.append({"name": label, "id": uri})
    manifest = {"platform": "colibri", "name": name, "space": space, "channels": records}
    Installation.parse(manifest)
    directory = profile_path(path)
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)

    # A fresh installation must never pick up volumes from an earlier project
    # even when its owner reuses the same display name and directory.
    project = f"wendy-isolated-{name}-{uuid.uuid4().hex[:16]}"
    (directory / "project").write_text(project + "\n", encoding="utf-8")
    (directory / "installation.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    credentials = directory / "credentials.json"
    credentials.touch(mode=0o600, exist_ok=False)
    credentials.write_text(json.dumps(dict.fromkeys(REQUIRED, ""), indent=2) + "\n", encoding="utf-8")


def read_file(directory: Path, name: str) -> str:
    path = directory / name
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError(f"{name} must be a regular file private to this installation")
    if name == "credentials.json" and os.name == "posix" and path.stat().st_mode & 0o077:
        raise ValueError("Restrict credentials.json to its owner (chmod 600)")
    return path.read_text(encoding="utf-8")


def credentials(directory: Path) -> dict[str, str]:
    values = json.loads(read_file(directory, "credentials.json"))
    if isinstance(values, dict):
        values.pop("COLIBRI_PASSWORD", None)  # Never forward legacy app passwords.
    if not isinstance(values, dict) or values.keys() - set(REQUIRED + OPTIONAL):
        raise ValueError("Unexpected credentials. Use only the Colibri and Claude fields for this installation")
    for key in REQUIRED + OPTIONAL:
        if key in OPTIONAL and key not in values:
            continue
        value = values.get(key)
        if not isinstance(value, str) or not value.strip() or any(c in value for c in "\r\n\0"):
            raise ValueError(f"Set {key} in credentials.json")
    return values


def compose(path: Path, action: str) -> int:
    directory = profile_path(path)
    project = read_file(directory, "project").strip()
    if not re.fullmatch(r"wendy-isolated-[a-z][a-z0-9-]{0,47}-[a-f0-9]{16}", project):
        raise ValueError("Invalid installation project. Use init to create a new installation")
    if action in ("check", "verify", "up", "login"):
        manifest = json.loads(read_file(directory, "installation.json"))
        Installation.parse(manifest)
        if manifest["platform"] != "colibri":
            raise ValueError("This image supports Colibri only")

    # No implicit .env, inherited Compose overrides, or host provider credentials.
    # Explicitly select both the project and the sole Compose file on every call.
    keys = {
        "HOME", "USER", "PATH", "TEMP", "TMP", "TMPDIR", "SSH_AUTH_SOCK", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME",
        "USERPROFILE", "SYSTEMROOT", "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMDATA", "WINDIR",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in keys or k.upper().startswith("DOCKER_")}
    env.update(COMPOSE_DISABLE_ENV_FILE="1", WENDY_PROJECT=project, WENDY_PROFILE=str(directory))
    if action == "up":
        env.update(credentials(directory))
    base = ["docker", "compose", "-p", project, "-f", str(COMPOSE)]
    if action == "login":
        values = credentials(directory)
        env.update({k: v for k, v in values.items() if k.startswith("COLIBRI_")})
        running = subprocess.run([*base, "ps", "--status", "running", "-q", "bot"],
                                 env=env, cwd=COMPOSE.parent, stdout=subprocess.PIPE)
        if running.returncode or running.stdout.strip():
            raise ValueError("Stop the isolated bot with down before replacing its session")
        if not sys.stdin.isatty():
            raise ValueError("Use an interactive terminal for login")
        password = getpass.getpass(f"Colibri account password for {values['COLIBRI_IDENTIFIER']} (hidden): ")
        if not password:
            raise ValueError("No password supplied")
        entry = ("import os; from wendy.installation import bind_storage, load_installation; "
                 "bind_storage(load_installation()); "
                 "os.execlp('node','node','services/colibri/host.mjs','--login')")
        return subprocess.run([*base, "run", "--rm", "-T", "--no-deps", "--entrypoint", "python",
                               "bot", "-c", entry], env=env, cwd=COMPOSE.parent, input=password.encode()).returncode
    args = [*base, *COMMANDS[action]]
    return subprocess.run(args, env=env, cwd=COMPOSE.parent, check=False).returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    init = commands.add_parser("init", help="create a fresh Colibri project, without starting it")
    init.add_argument("directory", type=Path)
    init.add_argument("--name", required=True)
    init.add_argument("--space", required=True, help="Colibri space DID")
    init.add_argument("--channel", action="append", required=True, help="name=at:space/... (repeatable)")
    for action in (*COMMANDS, "login"):
        commands.add_parser(action).add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "init":
            initialize(args.directory, args.name, args.space, args.channel)
            print(f"Created {profile_path(args.directory)}. Add fresh credentials before starting.")
            return 0
        return compose(args.directory, args.action)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
