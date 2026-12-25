"""Load the web service with disposable paths, even outside its Docker image."""

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

_web_root = Path(__file__).resolve().parents[1]
_storage = tempfile.TemporaryDirectory(prefix="wendy-web-tests-")
_root = Path(_storage.name)

# main creates its deployment directories at import. Keep tests away from /data
# and never pick up credentials from the caller's shell.
with patch.object(sys, "path", [str(_web_root), *sys.path]), patch.dict(os.environ, {
    "SITES_DIR": str(_root / "sites"),
    "GAMES_DIR": str(_root / "games"),
    "WENDY_DB_PATH": str(_root / "test.db"),
    "BRAIN_ACCESS_CODE": "",
    "DEPLOY_TOKEN": "",
    "GAMES_TOKEN": "",
    "WEBHOOK_SECRET": "",
}):
    import main  # noqa: F401


def pytest_unconfigure():
    _storage.cleanup()
