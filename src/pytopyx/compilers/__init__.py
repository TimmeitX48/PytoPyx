"""Compiler discovery and building native extension modules (.pyd) and
embedded standalone executables.

This package is split into focused modules that mirror a single build:

* :mod:`pytopyx.compilers.discovery`   — find a C compiler + describe Python,
* :mod:`pytopyx.compilers.toolkit`     — low-level shared build helpers,
* :mod:`pytopyx.compilers.pyd_build`   — build .pyd extensions / packages,
* :mod:`pytopyx.compilers.rust_build`  — build .pyd extensions via Rust/PyO3,
* :mod:`pytopyx.compilers.embed_build` — build a fully embedded exe.

The public, stable API is re-exported here (and from :mod:`pytopyx`).
"""

from .discovery import (
    MODULE_SUFFIX,
    NO_COMPILER_MESSAGE,
    W64DEVKIT_URL,
    Compiler,
    CompilerError,
    PythonEnv,
    compiler_from_path,
    discover_compilers,
    find_compiler,
    get_cython_version,
    module_stem,
    source_kind,
)
from .embed_build import build_embed
from .pyd_build import build_package, build_pyd
from .rust_build import build_rust

__all__ = [
    "MODULE_SUFFIX",
    "Compiler",
    "CompilerError",
    "PythonEnv",
    "NO_COMPILER_MESSAGE",
    "W64DEVKIT_URL",
    "compiler_from_path",
    "discover_compilers",
    "find_compiler",
    "get_cython_version",
    "module_stem",
    "source_kind",
    "build_embed",
    "build_pyd",
    "build_package",
    "build_rust",
]
