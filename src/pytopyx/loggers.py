"""Logging setup for PyToPyX.

Two audience levels, as requested:

  * **Detailed log** — written to a ``.log`` file (default ``<dest>.log``):
    every annotation, every import classification, every fallback decision,
    skips and warnings.  This is the full picture.
  * **Console** — deliberately concise: a short summary line and, unless
    ``--quiet`` is given, a compact list of applied annotations.

``setup_logger`` builds a single :class:`logging.Logger` with a file handler
(detail level) and an optional console handler (concise level).
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Optional

_FILE_FMT = "%(asctime)s %(levelname)-5s [%(name)s] %(message)s"
_CONSOLE_FMT = "%(message)s"


def setup_logger(
    name: str = "pytopyx",
    logfile: "str | Path | None" = None,
    *,
    verbose: bool = False,
    quiet: bool = False,
    console: bool = True,
) -> logging.Logger:
    """Create (or reuse) the PyToPyX logger.

    * ``logfile`` — path to the detailed log file.  When ``None`` no file
      handler is attached.  The parent directory is created if needed.
    * ``verbose`` — include DEBUG-level detail on the console too.
    * ``quiet`` — suppress the console handler entirely.
    """
    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()
    logger.propagate = False

    if logfile is not None:
        path = Path(logfile)
        if str(path) == "-":
            fh = logging.StreamHandler(sys.stdout)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = logging.FileHandler(path, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter(_FILE_FMT))
        logger.addHandler(fh)

    if console and not quiet:
        ch = logging.StreamHandler(sys.stderr)
        ch.setLevel(logging.DEBUG if verbose else logging.INFO)
        ch.setFormatter(logging.Formatter(_CONSOLE_FMT))
        logger.addHandler(ch)

    return logger
