"""Check the live runtime and source drift of all Wendy installations. Read only."""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def fingerprint(root):
    # Normalize Windows checkouts and Linux images. Include every Python module
    # (even the other adapters) so a partial deployment is visible.
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py"), key=lambda p: p.relative_to(root).as_posix()):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(path.read_text(encoding="utf-8").encode() + b"\0")
    return digest.hexdigest()[:16]


def probe():
    import sqlite3
    import urllib.request

    port = int(os.getenv("WENDY_PROXY_PORT", "8945"))
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as response:
        status = json.load(response)["status"]
    base = Path(os.getenv("WENDY_BASE_DIR", "/data/wendy"))
    path = Path(os.getenv("WENDY_DB_PATH", base / "shared/wendy.db"))
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
        turns = db.execute("SELECT COUNT(*) FROM conversation_turns WHERE phase='running'").fetchone()[0]
        wakes = db.execute("SELECT COUNT(*) FROM scheduled_wakes").fetchone()[0]
    print(json.dumps(dict(platform=os.getenv("WENDY_PLATFORM", "discord"), status=status,
                          revision=fingerprint(Path("/app/wendy")), turns=turns, wakes=wakes)))


def deployment_host():
    host = os.getenv("DEPLOY_HOST", "")
    if not host and (ROOT / ".env").is_file():
        for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
            if line.startswith("DEPLOY_HOST="):
                host = line.partition("=")[2].strip().strip("\"'")
                break
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", host):
        raise ValueError("Set DEPLOY_HOST or use --local-only")
    return host


def local_container(directory):
    project = (directory.expanduser() / "project").read_text().strip()
    if not re.fullmatch(r"wendy-isolated-[a-z][a-z0-9-]{0,47}-[a-f0-9]{16}", project):
        raise ValueError("Invalid installation project")
    ids = subprocess.check_output([
        "docker", "ps", "-q", "--filter", "label=com.docker.compose.project=" + project,
        "--filter", "label=com.docker.compose.service=bot",
        "--filter", "label=com.docker.compose.oneoff=False",
    ], text=True, timeout=10).split()
    if len(ids) != 1:
        raise ValueError("Expected one running bot")
    return ids[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local", type=Path, action="append", help="Installation directory, repeatable")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--local-only", action="store_true")
    group.add_argument("--server-only", action="store_true")
    args = parser.parse_args()
    targets = [] if args.local_only else [None]
    if not args.server_only:
        targets.extend(args.local or [Path.home() / "wendy-colibri"])
    revision = fingerprint(ROOT / "wendy")
    print(f"Checkout {revision}")
    source = ("import os,json,hashlib\nfrom pathlib import Path\n"
              + inspect.getsource(fingerprint) + "\n" + inspect.getsource(probe) + "\nprobe()\n")
    ok = True
    for directory in targets:
        label = directory.name if directory else "production"
        try:
            if directory:
                command = ["docker", "exec", "-i", local_container(directory), "python", "-"]
            else:
                command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", deployment_host(),
                           "sudo -n docker exec -i wendy python -"]
            process = subprocess.run(command, input=source, text=True, capture_output=True, timeout=15, check=True)
            info = json.loads(process.stdout)
            matches = info["revision"] == revision
            print(f"{label} ({info['platform']})  HTTP {info['status']}  {info['revision']} "
                  f"{'current' if matches else 'different'}  active turns {info['turns']}  wakes {info['wakes']}")
            ok &= matches and info["status"] == "ok"
        except (ValueError, OSError, KeyError, subprocess.SubprocessError) as exc:
            print(f"{label} unavailable ({exc})", file=sys.stderr)
            ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
