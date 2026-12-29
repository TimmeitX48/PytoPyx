"""``.pxd`` interface generation for cross-module ``cimport``.

Dots:
- ``render_pxd(pyx_source)`` turns an already-translated ``.pyx`` module into
  the matching ``.pxd`` interface (the ``cpdef``/``cdef`` function signatures
  and module-level ``cdef`` variables, with bodies stripped).
- ``is_cimportable_module`` answers whether a local module is safe to
  ``cimport``.

Cython rule this relies on: when a ``.pyx`` module exports ``cpdef``/``cdef``
declarations and a sibling ``.pxd`` declares them, an importer may ``cimport``
the module and call those functions as static C calls instead of Python
attribute lookups (real cross-module speedup).  The ``.pxd`` is the compile-time
interface; the ``.pyd`` (built from the ``.pyx``) is the runtime module.
"""

from __future__ import annotations

import re
from typing import Dict, Optional, Tuple

# A cpdef/cdef *function* declaration line emitted by the generator, e.g.
#   cpdef double compute(double a, double b):  # inferred: double (...)
# or
#   cdef int DEFAULT_HEIGHT = 820  # inferred: int (...)
# Multi-line signatures never occur (the generator emits one header per line).
_FUNC = re.compile(
    r"^\s*(?P<kw>cpdef|cdef)\s+(?P<decl>.+?)\s*:(?:\s*#.*)?$"
)
# A plain cdef module-level *variable* declaration line.
_VAR = re.compile(
    r"^\s*cdef\s+(?P<decl>[A-Za-z_][\w\[\]:, ]+=.*?)(?:\s*#.*)?$"
)


def render_pxd(pyx_source: str) -> str:
    """Render the ``.pxd`` interface matching an emitted ``.pyx`` module.

    Returns the Cython declarations (cpdef/cdef function signatures plus
    module-level cdef variables), with bodies and comments stripped.  Empty
    string when there is nothing cimport-able.
    """
    lines = []
    for raw in pyx_source.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        m = _FUNC.match(stripped)
        if m:
            lines.append(f"{m.group('kw')} {m.group('decl')}")
            continue
        # variable declarations are only meaningful at module top level
        v = _VAR.match(stripped)
        if v:
            lines.append(f"cdef {v.group('decl')}")
    if not lines:
        return ""
    return _HEADER + "\n".join(lines) + "\n"


_HEADER = (
    "# auto-generated interface for cross-module cimport\n"
    "# (editing here will not change module behaviour)\n"
)


def is_cimportable_module(pyx_source: str) -> bool:
    """Does an emitted ``.pyx`` expose enough of a C interface to cimport?"""
    return any(
        _FUNC.match(line.strip())
        for line in pyx_source.splitlines()
    )


def render_pxd_from_signatures(
    signatures: "Dict[str, Tuple[Optional[str], Dict]]",
) -> str:
    """Render a ``.pxd`` from a module's function signature map.

    *signatures* maps ``funcname -> (return_ctype, {arg: ctype})`` (exactly the
    shape produced by ``ModuleResolver.local_signatures``).  Only entries with a
    full signature (return + every arg typed) become ``cpdef`` declarations
    (matching what the generator would emit for the module); the rest are
    skipped so the interface only promises what is actually compiled.
    """
    decls = []
    for name, (ret, args) in signatures.items():
        if ret is None or not args or not all(args.values()):
            continue
        arglist = ", ".join(f"{ct} {an}" for an, ct in args.items())
        decls.append(f"cpdef {ret} {name}({arglist})")
    if not decls:
        return ""
    return _HEADER + "\n".join(decls) + "\n"
