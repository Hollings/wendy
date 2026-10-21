"""Pytest configuration and fixtures."""

import os
import sys
from pathlib import Path

# Add bot module to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

# run_cli tests must not start the real cache proxy (a loopback listener that
# forwards to api.anthropic.com); tests/test_cache_proxy.py builds its own.
os.environ.setdefault("WENDY_CACHE_PROXY", "0")
