"""Shared pytest fixtures.

The project uses a ``src/`` layout, so ``pythonpath = src`` in ``pytest.ini``
already puts ``pytopyx`` on ``sys.path``.  This module provides a couple of
tiny helpers used across the test files.
"""

from __future__ import annotations

from pathlib import Path

import pytest

SAMPLES = Path(__file__).parent / "samples"


@pytest.fixture
def samples_dir() -> Path:
    return SAMPLES
