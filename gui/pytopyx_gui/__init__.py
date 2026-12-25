"""PytoPyx desktop GUI toolkit.

The heavy lifting (window, WebView2 host, native file dialogs) lives in the
Rust ``appkit`` extension (a ``.pyd`` sharing the ABI of the bundled Python).
This package locates and drives it; when the native window is missing it
degrades to a console fallback so the app stays runnable headless.
"""

from ._bridge import bridge, available, version

__all__ = ["bridge", "available", "version"]