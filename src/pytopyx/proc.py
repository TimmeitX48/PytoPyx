"""Starting compilers and other command-line tools."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

# A program without a console (the packaged GUI) would otherwise flash a black
# window for every tool it starts.
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def run_tool(cmd: "list[str] | str", **kwargs) -> "subprocess.CompletedProcess":
    """``subprocess.run`` with captured text output, for build tools.

    The tool's own folder goes first on PATH: gcc looks there for ``as`` and
    ``ld``, so a compiler works right after unpacking, without being installed.
    A string is passed on as it is: ``cmd /c`` has quoting rules of its own.
    """
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("text", True)
    kwargs.setdefault("errors", "replace")
    kwargs.setdefault("creationflags", NO_WINDOW)
    if isinstance(cmd, str):
        return subprocess.run(cmd, **kwargs)
    tool = Path(cmd[0])
    if tool.is_absolute() and str(tool) != sys.executable:
        env = dict(kwargs.get("env") or os.environ)
        env["PATH"] = str(tool.parent) + os.pathsep + env.get("PATH", "")
        kwargs["env"] = env
    return subprocess.run(cmd, **kwargs)
