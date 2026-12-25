"""Entry point for ``pytopyx.exe`` (embedded CLI dogfood).

Delegates ``-m <module>`` subprocess calls (``cython -m ...``, ``pip ...``)
to the bundled interpreter, exactly like ``gui/entry.py`` does for the GUI;
otherwise it runs the PytoPyx command-line interface.
"""

import runpy
import sys

from pytopyx.cli import main as cli_main


def main():
    args = sys.argv[1:]

    # -m module passthrough (enables cython/pytopyx/pip subprocesses)
    if args[:2] == ["-m"] or (args and args[0].startswith("-m")):
        if len(args) >= 2 and args[0] == "-m":
            mod = args[1]
            rest = args[2:]
        elif args and args[0].startswith("-m") and len(args[0]) > 2:
            mod = args[0][2:]
            rest = args[1:]
        else:
            print("error: -m requires a module name", file=sys.stderr)
            sys.exit(2)
        old_argv = sys.argv[:]
        sys.argv = [f"{sys.executable} -m {mod}"] + rest
        try:
            runpy.run_module(mod, run_name="__main__", alter_sys=True)
        except SystemExit as exc:
            sys.exit(exc.code if isinstance(exc.code, int) else 1)
        finally:
            sys.argv = old_argv
        return

    sys.exit(cli_main())


if __name__ == "__main__":
    main()