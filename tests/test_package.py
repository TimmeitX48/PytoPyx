"""Package-level sanity checks: version format and exported public API."""

from __future__ import annotations

import re

import pytopyx


def test_version_is_non_empty_string():
    assert isinstance(pytopyx.__version__, str)
    assert re.fullmatch(r"\d+\.\d+\.\d+", pytopyx.__version__)


def test_public_api_exported():
    for name in (
        "Translator",
        "TypeInferencer",
        "PyxGenerator",
        "Config",
        "CythonBackend",
        "RustPyO3Backend",
        "make_backend",
        "Compiler",
        "PythonEnv",
        "build_embed",
        "__version__",
    ):
        assert hasattr(pytopyx, name), f"public API missing: {name}"
