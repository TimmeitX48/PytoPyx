"""Entry point of ``pytopyx-gui.exe``."""

import sys

from pytopyx.cli import main as cli_main
from pytopyx_gui.app import main as gui_main


def main():
    args = sys.argv[1:]
    # Builds start ``<sys.executable> -m cython``, which is this program.
    if args and args[0].startswith("-m"):
        return cli_main(args)
    return gui_main(args[0] if args else None)


if __name__ == "__main__":
    sys.exit(main())
