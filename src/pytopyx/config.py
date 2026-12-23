"""Load a PyToPyX JSON config and build a Cython prelude.

The config lets a user teach the tool about C library entry points that a plain
``.py`` source cannot express.  It is loaded from a JSON file (``--config`` on
the CLI) and rendered verbatim at the top of the generated ``.pyx`` *before*
the Python source, so any ``cdef extern`` / ``cimport`` declarations are
visible to the whole module.

Schema (all keys optional)::

    {
      "cimport": ["libc.math cimport sin, cos"],      # or ["some.pxd"]
      "extern_headers": [
        {
          "header": "math.h",
          "declarations": ["double sin(double x)", "double cos(double x)"]
        }
      ]
    }

``cimport`` entries are emitted verbatim (each item is one line).  Each
``extern_headers`` block becomes::

    cdef extern from "<header>":
        double sin(double x)
        double cos(double x)

The declarations and cimport strings are taken as trusted Cython source and are
emitted as-is.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import List, Optional


class ConfigError(ValueError):
    """Raised when a PyToPyX config file is invalid."""


class Config:
    """Parsed PyToPyX configuration."""

    def __init__(
        self,
        cimport_lines: "Optional[List[str]]" = None,
        extern_blocks: "Optional[List[tuple]]" = None,
    ) -> None:
        self.cimport_lines: List[str] = cimport_lines or []
        # each block: (header, [declaration, ...])
        self.extern_blocks: List[tuple] = extern_blocks or []

    @classmethod
    def empty(cls) -> "Config":
        return cls()

    @classmethod
    def from_file(cls, path: "str | Path") -> "Config":
        p = Path(path)
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise ConfigError(f"config file not found: {p}")
        except json.JSONDecodeError as exc:
            raise ConfigError(f"invalid JSON in {p}: {exc.msg}") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"config in {p} must be a JSON object")

        cimport_lines: List[str] = []
        raw_cimport = data.get("cimport", [])
        if not isinstance(raw_cimport, list):
            raise ConfigError("'cimport' must be a list of strings")
        for item in raw_cimport:
            if not isinstance(item, str):
                raise ConfigError("'cimport' items must be strings")
            cimport_lines.append(item.strip())

        extern_blocks: List[tuple] = []
        raw_extern = data.get("extern_headers", [])
        if not isinstance(raw_extern, list):
            raise ConfigError("'extern_headers' must be a list of objects")
        for block in raw_extern:
            if not isinstance(block, dict):
                raise ConfigError("'extern_headers' items must be objects")
            header = block.get("header")
            declarations = block.get("declarations", [])
            if not isinstance(header, str) or not header:
                raise ConfigError("each extern block needs a non-empty 'header'")
            if not isinstance(declarations, list) or not all(
                isinstance(d, str) for d in declarations
            ):
                raise ConfigError("'declarations' must be a list of strings")
            extern_blocks.append((header.strip(), [d.strip() for d in declarations]))

        return cls(cimport_lines=cimport_lines, extern_blocks=extern_blocks)

    def render_prelude(self) -> str:
        """Return the Cython prelude source lines to prepend to the output."""
        lines: List[str] = []
        for line in self.cimport_lines:
            lines.append(line)
        if self.cimport_lines and self.extern_blocks:
            lines.append("")
        for header, declarations in self.extern_blocks:
            lines.append(f'cdef extern from "{header}":')
            for decl in declarations:
                lines.append(f"    {decl}")
            lines.append("")
        return "\n".join(lines).rstrip() + ("\n\n" if lines else "")
