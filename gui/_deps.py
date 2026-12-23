"""Never run.  These imports make the build ship what the packaged GUI needs
to build programs itself."""

import cython            # noqa: F401
import pygments          # noqa: F401
import pefile            # noqa: F401
import pytopyx.cli       # noqa: F401
import pytopyx.compilers  # noqa: F401
import pytopyx_gui.app   # noqa: F401
