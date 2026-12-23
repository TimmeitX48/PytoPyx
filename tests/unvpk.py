"""unvpk — pure-Python wrapper around unvpk.dll (GPAK reader).

Loads ``unvpk.dll`` at runtime via ``ctypes`` and resolves its exports by
ordinal (the DLL ships without any named exports). No ``.pyd``, no build step:
this source file is plain Python and works on any CPython 3.x on Windows x64.

The DLL is located via:

1. the ``UNVPK_DLL`` environment variable, else
2. ``tooling/unvpk.dll`` next to this repo layout, else
3. ``target/release/unvpk.dll`` (falls back to ``target/debug/unvpk.dll``).

Public API mirrors the C ABI 1:1 but in a pythonic form:

    with Unvpk("data.pak", key=b"s3cret") as a:
        print(a.list())
        blob = a.read("sub/data.bin")

Errors are raised as :class:`UnvpkError` carrying the numeric code and the
ERR_* name. GPAK v1-v4 archives are supported; encrypted ones require the same key
that ``vpk.exe pack --key`` used; pass it as ``str`` (utf-8) or ``bytes``.
"""

import ctypes
import ctypes.util
import os
from typing import List, Optional, Union

__all__ = ["Unvpk", "UnvpkError", "error_names", "get_dll_path", "version", "keybuf"]

_CB = ctypes.CFUNCTYPE(None, ctypes.c_char_p, ctypes.c_void_p)
_P_OPEN = ctypes.CFUNCTYPE(ctypes.c_uint64, ctypes.c_char_p,
                           ctypes.POINTER(ctypes.c_ubyte), ctypes.c_uint32, ctypes.c_uint32)
_P_READ = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_uint64, ctypes.c_char_p,
                           ctypes.POINTER(ctypes.c_ubyte), ctypes.c_size_t)
_P_STAT = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_uint64, ctypes.c_char_p,
                           ctypes.POINTER(ctypes.c_uint64))
_P_LIST = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_uint64, _CB, ctypes.c_void_p)
_P_CLOSE = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_uint64)
_P_VERSION = ctypes.CFUNCTYPE(ctypes.c_int32)
_P_ERROR = ctypes.CFUNCTYPE(ctypes.c_int32)

error_names = {
    -1: "ERR_ARG",
    -2: "ERR_UTF8",
    -3: "ERR_OPEN",
    -4: "ERR_BAD_MAGIC",
    -5: "ERR_VERSION",
    -6: "ERR_NEEDS_KEY",
    -7: "ERR_KEY",
    -8: "ERR_IO",
    -9: "ERR_ZSTD",
    -10: "ERR_NOT_FOUND",
    -11: "ERR_BUFFER",
    -12: "ERR_STALE",
    -14: "ERR_SIZE",
    -99: "ERR_PANIC",
}

_ORDINALS = {1: _P_OPEN, 2: _P_READ, 3: _P_STAT, 4: _P_LIST, 5: _P_CLOSE,
             6: _P_VERSION, 7: _P_ERROR}

_dll = None
_loaded_path = None


def get_dll_path() -> Optional[str]:
    """Return the absolute path of the unvpk.dll that will be loaded."""
    env = os.environ.get("UNVPK_DLL")
    if env:
        return os.path.abspath(env)
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = (
        os.path.join(here, "..", "tooling", "unvpk.dll"),
        os.path.join(here, "..", "target", "release", "unvpk.dll"),
        os.path.join(here, "..", "target", "debug", "unvpk.dll"),
    )
    for cand in candidates:
        cand = os.path.normpath(cand)
        if os.path.exists(cand):
            return cand
    return None


def _ensure_dll():
    global _dll, _loaded_path
    if _dll is not None:
        return _dll
    path = get_dll_path()
    if path is None:
        raise UnvpkError(-3, "unvpk.dll not found; build it or set UNVPK_DLL")
    k32 = ctypes.windll.kernel32
    k32.LoadLibraryW.argtypes = [ctypes.c_wchar_p]
    k32.LoadLibraryW.restype = ctypes.c_void_p
    k32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.GetProcAddress.restype = ctypes.c_void_p
    hm = k32.LoadLibraryW(path)
    if not hm:
        raise UnvpkError(-3, f"could not load {path}")
    fns = {}
    for ordinal, proto in _ORDINALS.items():
        addr = k32.GetProcAddress(hm, ctypes.c_void_p(ordinal))
        if not addr:
            raise UnvpkError(-3, f"export ordinal {ordinal} not found in {path}")
        fns[ordinal] = ctypes.cast(addr, proto)
    _loaded_path = path
    _dll = fns
    return fns


def version() -> int:
    """Version indicator exported by the DLL (0x400 = GPAK v4, older ones readable)."""
    return _ensure_dll()[6]()


def keybuf(s1: bytes, s2: bytes, s3: bytes) -> bytes:
    """Return the protected pack key bytes computed inside unvpk.dll.

    Calls the DLL export that derives the key natively (ordinal 9), so the key
    is never assembled in Python.  Returns the 64-byte ASCII hex key.
    """
    n = len(s1)
    if n == 0 or n != len(s2) or n != len(s3):
        raise UnvpkError(-1, "keybuf shares must be equal non-empty length")
    k32 = ctypes.windll.kernel32
    k32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.GetProcAddress.restype = ctypes.c_void_p
    path = get_dll_path()
    if path is None:
        raise UnvpkError(-3, "unvpk.dll not found; build it or set UNVPK_DLL")
    k32.LoadLibraryW.argtypes = [ctypes.c_wchar_p]
    k32.LoadLibraryW.restype = ctypes.c_void_p
    hm = k32.LoadLibraryW(path)
    if not hm:
        raise UnvpkError(-3, f"could not load {path}")
    addr = k32.GetProcAddress(hm, ctypes.c_void_p(9))
    if not addr:
        raise UnvpkError(-3, "export ordinal 9 (unvpk_keybuf) not found in unvpk.dll")
    proto = ctypes.CFUNCTYPE(
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_ubyte),
        ctypes.POINTER(ctypes.c_ubyte),
        ctypes.POINTER(ctypes.c_ubyte),
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_ubyte),
    )
    fn = ctypes.cast(addr, proto)
    a = (ctypes.c_ubyte * n).from_buffer_copy(s1)
    b = (ctypes.c_ubyte * n).from_buffer_copy(s2)
    c = (ctypes.c_ubyte * n).from_buffer_copy(s3)
    out = (ctypes.c_ubyte * 64)()
    rc = fn(a, b, c, n, out)
    if rc != 0:
        raise UnvpkError(rc, "unvpk_keybuf failed")
    return bytes(out)


class UnvpkError(Exception):
    """Raised when unvpk.dll reports an error code."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code

    @property
    def name(self) -> str:
        return error_names.get(self.code, f"UNKNOWN({self.code})")

    def __str__(self) -> str:
        return f"{self.name} ({self.code}): {super().__str__()}"


class Unvpk:
    """Read-only handle to a GPAK archive.

    ``open()`` is lazy: the archive is opened on the first method call (or on
    ``__enter__``). Closing is automatic via the context manager or explicit
    ``close()``; a closed instance rejects further use.
    """

    def __init__(self, path: Union[str, os.PathLike],
                 key: Union[str, bytes, None] = None):
        self.path = os.fspath(path)
        self.key = key
        self._handle = None
        self._closed = False
        self._fn = _ensure_dll()

    @property
    def handle(self) -> Optional[int]:
        return self._handle

    def open(self) -> int:
        """Open the archive and return the low-level handle id."""
        if self._closed:
            raise UnvpkError(-12, "archive is closed")
        if self._handle is not None:
            return self._handle
        key_ar = None
        key_len = ctypes.c_uint32(0)
        if self.key is not None:
            kb = self.key.encode("utf-8") if isinstance(self.key, str) else bytes(self.key)
            key_ar = (ctypes.c_ubyte * len(kb)).from_buffer_copy(kb)
            key_len = ctypes.c_uint32(len(kb))
        handle = self._fn[1](self.path.encode("utf-8"), key_ar, key_len, 0)
        if handle == 0:
            raise UnvpkError(self._last_error(), "cannot open archive")
        self._handle = handle
        return handle

    def _ensure(self) -> int:
        if self._handle is None:
            return self.open()
        return self._handle

    def _last_error(self) -> int:
        return self._fn[7]()

    def stat(self, name: str) -> int:
        """Original (uncompressed) byte size of ``name``."""
        h = self._ensure()
        out = ctypes.c_uint64(0)
        rc = self._fn[3](h, name.encode("utf-8"), ctypes.byref(out))
        if rc != 0:
            raise UnvpkError(self._last_error(), f"stat failed for {name!r}")
        return out.value

    def read(self, name: str) -> bytes:
        """Read ``name`` fully and return its bytes."""
        size = self.stat(name)
        buf = (ctypes.c_ubyte * max(size, 1))()
        rc = self._fn[2](self._ensure(), name.encode("utf-8"), buf, len(buf))
        if rc < 0:
            raise UnvpkError(self._last_error(), f"read failed for {name!r}")
        return bytes(buf[:rc])

    def list(self) -> List[str]:
        """Return all file names in the archive (sorted by the caller)."""
        names: List[str] = []

        @_CB
        def cb(name, _ctx):
            names.append(name.decode("utf-8"))

        h = self._ensure()
        rc = self._fn[4](h, cb, None)
        if rc != 0:
            raise UnvpkError(self._last_error(), "list failed")
        return names

    def close(self) -> None:
        self._closed = True
        if self._handle is None:
            return
        rc = self._fn[5](self._handle)
        self._handle = None
        if rc != 0:
            raise UnvpkError(self._last_error(), "close failed")

    def __enter__(self) -> "Unvpk":
        self.open()
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False


if __name__ == "__main__":
    print("unvpk.dll:", get_dll_path())
    print("version  :", hex(version()))