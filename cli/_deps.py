"""AST stub shipped as an extra source for the CLI self-build.

This file is never executed by the CLI wrapper — it only exists so the embed
auto-collector's static import scan sees a ``cython -> pygments -> pefile ->
pytopyx`` chain at *top level* (local modules count only top-level imports as
strict).  Because it is one of ``build_embed``'s sources, those imports are
resolved as strict and the packages are shipped as bytecode into ``_libs/``,
turning the packed ``pytopyx.exe`` into a fully self-contained compiler (it
can run ``cython``, parse PE files and drive ``build_embed`` without an
external Python installation).
"""

import cython            # noqa: F401
import pygments          # noqa: F401
import pefile            # noqa: F401
import pytopyx.cli       # noqa: F401
import pytopyx.compilers  # noqa: F401