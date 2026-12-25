"""PytoPyx - Python to Cython (.pyx) translator and app packager.

PytoPyx reads a plain Python source file via ``ast.parse``, runs a light
static type inference pass and emits an optimized ``.pyx`` file annotated
with Cython ``cdef`` / ``cpdef`` declarations that give a real speed-up.
Beyond one-shot translation it can compile the result into a native ``.pyd``
extension and ``embed`` a whole application into a standalone ``.exe`` with
auto-collected dependencies, a persistent build cache and optional
GPAK-packed protected assets.

The core library itself has no hard dependencies (standard library ``ast``
only); ``Cython``, ``numpy`` and ``pefile`` are required exclusively by the
optional extra feature groups (see ``pyproject.toml``).
"""

from pytopyx import backends
from pytopyx.backends import Backend, CythonBackend, RustPyO3Backend, make_backend
from pytopyx.compilers import (
    Compiler,
    PythonEnv,
    build_embed,
    build_rust,
)
from pytopyx.config import Config
from pytopyx.generator import PyxGenerator
from pytopyx.inferencer import TypeInferencer
from pytopyx.models import Annotation, ClassInfo, FunctionInfo, TypeInfo
from pytopyx.translator import Translator
from pytopyx._version import __version__
__all__ = [
    "Translator",
    "Annotation",
    "TypeInfo",
    "FunctionInfo",
    "ClassInfo",
    "TypeInferencer",
    "PyxGenerator",
    "Config",
    "Backend",
    "CythonBackend",
    "RustPyO3Backend",
    "make_backend",
    "backends",
    "Compiler",
    "PythonEnv",
    "build_embed",
    "build_rust",
    "__version__",
]
