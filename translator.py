#!/usr/bin/env python3
"""Thin CLI wrapper that keeps the documented invocation compatible:

    python translator.py input.py output.pyx

It simply delegates to the real implementation inside the ``pytopyx``
package, so there is a single source of truth for the translation logic.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Make the bundled package importable when running this file directly without
# installing the wheel (the ``src/`` layout is not on sys.path by default).
ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from pytopyx.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
