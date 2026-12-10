"""Shared test setup: make the tool at the repository root importable."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "collab.py"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
