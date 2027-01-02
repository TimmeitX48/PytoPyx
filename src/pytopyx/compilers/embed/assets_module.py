from __future__ import annotations

import os
from pathlib import Path

from ..toolkit import _CACHE_DIR

# mini-D virtual root for embedded modules' ``os.path.dirname(__file__)``.
# ``_pytopyx_assets.resolve`` strips this prefix (and any Windows backslashes)
# before matching a stem/entry in the packed archives.
_ASSET_VROOT = "/_pytopyx"


# Everything the generated module imports.
_ASSETS_IMPORTS = (
    "atexit", "builtins", "ctypes", "hashlib", "io", "os", "pathlib", "shutil", "stat",
    "sys", "tempfile")


def _assets_stub() -> Path:
    """A stand-in for the generated module, used by the dependency scan.

    The real module is written only after the scan (it contains the key), but
    its imports have to be shipped, ``_ctypes.pyd`` above all.  The stub lives
    at a fixed path so that the cached scan stays valid between builds."""
    path = _CACHE_DIR / "assets-stub" / "_pytopyx_assets.py"
    text = "".join(f"import {name}\n" for name in _ASSETS_IMPORTS)
    if not path.is_file() or path.read_text(encoding="utf-8") != text:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return path


_FILE_ACCESS = r'''

# ------------------------------------------------------ ordinary file access
# open(), os.stat(), os.listdir() and os.path.isfile/isdir/exists see the
# packed files where the unpacked folders would be: next to the exe.  Files
# opened by C libraries are not covered.

_files = {}
_dirs = {}


def _load_index():
    if not _PAK_STEMS:
        return
    dll, fns = _unvpk_fns()
    cb = _ctypes.CFUNCTYPE(None, _ctypes.c_char_p, _ctypes.c_void_p)
    f_list = _ctypes.cast(
        _ctypes.windll.kernel32.GetProcAddress(
            dll._handle, _ctypes.c_void_p(4)),
        _ctypes.CFUNCTYPE(_ctypes.c_int32, _ctypes.c_uint64, cb,
                          _ctypes.c_void_p))
    key_buf, key_len = _key_buffer()
    for stem in _PAK_STEMS:
        pak = _os.path.join(_resources_dir(), stem, stem + '.pak')
        handle = fns[1](pak.encode('utf-8'), key_buf, key_len, 0)
        if handle == 0:
            raise RuntimeError('cannot open %s' % pak)
        try:
            names = []

            def _collect(name, _ctx):
                names.append(name.decode('utf-8'))

            f_list(handle, cb(_collect), None)
            for name in names:
                size = _ctypes.c_uint64(0)
                if fns[3](handle, name.encode('utf-8'),
                          _ctypes.byref(size)) != 0:
                    continue
                _files[name.lower()] = (stem, name, size.value)
                while '/' in name:
                    name, leaf = name.rsplit('/', 1)
                    _dirs.setdefault(name.lower(), {})[leaf.lower()] = leaf
        finally:
            fns[5](handle)


def patch_files():
    import builtins
    import stat

    if _files:
        return
    _load_index()
    exe_dir = _os.path.dirname(_os.path.abspath(_sys.executable))
    root = _os.path.normcase(exe_dir) + _os.sep
    vroot = _os.path.normcase(_VROOT)
    real_open, real_stat, real_listdir = _io.open, _os.stat, _os.listdir

    # Before Python 3.12 os.path.exists() and the like call os.stat(), which
    # is replaced below.
    def real_mode(path):
        try:
            return real_stat(path).st_mode
        except (OSError, ValueError):
            return 0

    def real_isfile(path):
        return stat.S_ISREG(real_mode(path))

    def real_isdir(path):
        return stat.S_ISDIR(real_mode(path))

    def real_exists(path):
        return real_mode(path) != 0

    def locate(path):
        """(path on disk, name in the archives or None)"""
        if not isinstance(path, (str, _os.PathLike)):
            return path, None
        text = _os.fspath(path)
        if not isinstance(text, str) or not text:
            return path, None
        full = _os.path.abspath(text)
        tail = _os.path.splitdrive(full)[1]
        low = _os.path.normcase(tail)
        if low == vroot or low.startswith(vroot + _os.sep):
            path = full = exe_dir + tail[len(vroot):]
        low = _os.path.normcase(full)
        if low.startswith(root):
            return path, low[len(root):].replace(_os.sep, '/').lower()
        if not _os.path.isabs(text):
            return path, _os.path.normpath(text).replace(_os.sep, '/').lower()
        return path, None

    def packed(path, table):
        """Like locate(), but the name is None if a real file is there."""
        path, name = locate(path)
        if name not in table or real_exists(path):
            name = None
        return path, name

    def open(file, mode='r', buffering=-1, encoding=None, errors=None,
             newline=None, closefd=True, opener=None):
        path, name = packed(file, _files)
        if name is None or set(mode) & set('wax+'):
            return real_open(path, mode, buffering, encoding, errors, newline,
                             closefd, opener)
        stem, entry, size = _files[name]
        data = _pak_entry(stem, entry) if size else b''
        if data is None:
            raise OSError('cannot read %s from the archive' % entry)
        raw = _io.BytesIO(data)
        if 'b' in mode:
            return raw
        return _io.TextIOWrapper(raw, encoding, errors, newline)

    def fake_stat(kind, size):
        when = int(real_stat(_sys.executable).st_mtime)
        return _os.stat_result((kind, 0, 0, 1, 0, 0, size, when, when, when))

    def stat_(path, *args, **kwargs):
        path, name = locate(path)
        try:
            return real_stat(path, *args, **kwargs)
        except FileNotFoundError:
            if name in _files:
                return fake_stat(stat.S_IFREG | 0o444, _files[name][2])
            if name in _dirs:
                return fake_stat(stat.S_IFDIR | 0o555, 0)
            raise

    def listdir(path='.'):
        path, name = locate(path)
        found = dict(_dirs.get(name, {}))
        if not found:
            return real_listdir(path)
        if real_isdir(path):
            found.update((n.lower(), n) for n in real_listdir(path))
        return list(found.values())

    def isfile(path):
        path, name = locate(path)
        return real_isfile(path) or name in _files

    def isdir(path):
        path, name = locate(path)
        return real_isdir(path) or name in _dirs

    def exists(path):
        path, name = locate(path)
        return real_exists(path) or name in _files or name in _dirs

    builtins.open = _io.open = open
    _os.stat = stat_
    _os.listdir = listdir
    _os.path.isfile = isfile
    _os.path.isdir = isdir
    _os.path.exists = exists
    # pathlib keeps its own references to these functions up to Python 3.10.
    accessor = getattr(_pathlib, '_normal_accessor', None)
    if accessor is not None:
        accessor.stat = stat_
        accessor.listdir = listdir
        if getattr(accessor, 'open', None) is real_open:
            accessor.open = open
'''


def _write_assets_module(
    work: Path,
    stems: "list[str]",
    key: str,
    mode: str,
    dll_hashes: "dict[str, str] | None" = None,
) -> Path:
    """Generate the embedded ``_pytopyx_assets`` DLL loader.

    The module is plain stdlib-only Python that is compiled into the exe.  The
    *seed* (the ``--vpk-key`` string, user-supplied or auto-generated) never
    appears verbatim: it is XOR-folded into three random shares
    (``_KEY_SHARES``) and ``_key_buffer()`` passes them to ``unvpk_keybuf``
    (ordinal 9 of ``unvpk.dll``), which recombines the shares inside the
    RustAegis VM and derives the actual 256-bit GPAK key with native SHA-256
    entirely inside the DLL — no seed assembly or key derivation ever happens
    in Python.  This matches the ``_derive_vpk_key(seed)`` the pack step used
    (pack == read).  It exposes
    ``start()`` returning a base URL for the assets and
    ``stop()``/``active()``/``url(path)`` helpers.

    *dll_hashes* maps the shipped reader DLL names (``assetsrv.dll`` /
    ``unvpk.dll``) to the SHA-256 of the exact binaries that were staged into
    ``_resources\\vpk\\`` at build time; the loader refuses to touch a DLL
    that does not match its baked hash (tamper protection, D.2) and hardens
    the DLL search directories before first load (D.1).

    In addition to the extract/serve servers it ships an in-process, HTTP-free
    shim used by pygame apps: ``resolve(path)`` maps a (mini-D virtual or
    CWD-relative) asset path onto a pak entry and returns its bytes, and
    ``patch_pygame()`` routes ``pygame.image.load`` / ``pygame.font.Font`` /
    ``pygame.mixer.Sound`` / ``pygame.mixer.music.load`` through it.  The
    shim applies regardless of *mode* and is a no-op when pygame is absent."""
    key_bytes = key.encode("utf-8")
    n = len(key_bytes)
    _s1 = os.urandom(n)
    _s2 = os.urandom(n)
    _s3 = bytes(x ^ y ^ z for x, y, z in zip(_s1, _s2, key_bytes))
    key_shares = "(%r, %r, %r)" % (_s1.hex(), _s2.hex(), _s3.hex())
    stems_repr = repr(stems)
    dll_hashes_repr = repr(dict(dll_hashes or {}))
    text = (
        "# generated by PytoPyx embed --pack-assets (do not edit)\n"
        "import atexit as _atexit\n"
        "import ctypes as _ctypes\n"
        "import hashlib as _hashlib\n"
        "import io as _io\n"
        "import os as _os\n"
        "import pathlib as _pathlib\n"
        "import shutil as _shutil\n"
        "import sys as _sys\n"
        "import tempfile as _tempfile\n"
        "\n"
        "_MODE = " + repr(mode) + "\n"
        f"_KEY_SHARES = {key_shares}\n"
        f"_PAK_STEMS = {stems_repr}\n"
        f"_VROOT = {repr(_ASSET_VROOT)}\n"
        f"_DLL_HASHES = {dll_hashes_repr}\n"
        "\n"
        "_srv = None\n"
        "_extract_root = None\n"
        "_pygame_patched = False\n"
        "\n"
        "\n"
        "def _resources_dir():\n"
        "    override = _os.environ.get('PYTOPYX_ASSETS_DIR')\n"
        "    if override:\n"
        "        return override\n"
        "    return _os.path.join(\n"
        "        _os.path.dirname(_os.path.abspath(_sys.executable)), '_resources')\n"
        "\n"
        "\n"
        "# D.1/D.2: hardened DLL loading.  Before any reader DLL is loaded we\n"
        "# restrict the process-wide default DLL search to the approved\n"
        "# directories (app dir + system32 + the _resources\\vpk folder we\n"
        "# explicitly add; the current directory is excluded) and refuse to\n"
        "# touch a DLL whose SHA-256 does not match the hash frozen into this\n"
        "# module when the exe was built.  The hash check is cached, so the\n"
        "# in-process shim's per-asset reads do not re-hash the reader.\n"
        "_LOAD_LIBRARY_SEARCH_DEFAULT_DIRS = 0x00001000\n"
        "_dll_search_hardened = False\n"
        "_verified = {}\n"
        "\n"
        "\n"
        "def _harden_dll_search():\n"
        "    global _dll_search_hardened\n"
        "    if _dll_search_hardened:\n"
        "        return\n"
        "    try:\n"
        "        k32 = _ctypes.windll.kernel32\n"
        "        k32.SetDefaultDllDirectories.argtypes = [_ctypes.c_uint32]\n"
        "        k32.SetDefaultDllDirectories.restype = _ctypes.c_int32\n"
        "        k32.SetDefaultDllDirectories(_LOAD_LIBRARY_SEARCH_DEFAULT_DIRS)\n"
        "        add = k32.AddDllDirectory\n"
        "        add.argtypes = [_ctypes.c_wchar_p]\n"
        "        add.restype = _ctypes.c_void_p\n"
        "        add(_os.path.abspath(_os.path.join(_resources_dir(), 'vpk')))\n"
        "    except Exception:\n"
        "        pass\n"
        "    _dll_search_hardened = True\n"
        "\n"
        "\n"
        "def _load_verified_dll(name):\n"
        "    got = _verified.get(name)\n"
        "    if got is not None:\n"
        "        return got\n"
        "    expected = _DLL_HASHES.get(name)\n"
        "    if expected is None:\n"
        "        raise RuntimeError(\n"
        "            'no baked SHA-256 for %s; rebuild with pack-assets' % name)\n"
        "    path = _os.path.join(_resources_dir(), 'vpk', name)\n"
        "    try:\n"
        "        with open(path, 'rb') as _fh:\n"
        "            digest = _hashlib.sha256(_fh.read()).hexdigest()\n"
        "    except OSError as e:\n"
        "        raise RuntimeError('cannot read %s: %s' % (path, e))\n"
        "    if digest != expected:\n"
        "        raise RuntimeError(\n"
        "            'SHA-256 mismatch for %s: refusing to load a tampered DLL' "
        "% name)\n"
        "    _harden_dll_search()\n"
        "    dll = _ctypes.WinDLL(path)\n"
        "    _verified[name] = dll\n"
        "    return dll\n"
        "\n"
        "\n"
        "def _key_buffer():\n"
        "    s1, s2, s3 = (bytes.fromhex(h) for h in _KEY_SHARES)\n"
        "    n = len(s1)\n"
        "    dll = _verified.get('unvpk.dll')\n"
        "    if dll is None:\n"
        "        dll = _load_verified_dll('unvpk.dll')\n"
        "    hm = dll._handle\n"
        "    k32 = _ctypes.windll.kernel32\n"
        "    k32.GetProcAddress.argtypes = [_ctypes.c_void_p, _ctypes.c_void_p]\n"
        "    k32.GetProcAddress.restype = _ctypes.c_void_p\n"
        "    addr = k32.GetProcAddress(hm, _ctypes.c_void_p(9))\n"
        "    if not addr:\n"
        "        raise RuntimeError('unvpk.dll export 9 missing')\n"
        "    fn = _ctypes.cast(addr, _ctypes.CFUNCTYPE(\n"
        "        _ctypes.c_int32,\n"
        "        _ctypes.POINTER(_ctypes.c_ubyte),\n"
        "        _ctypes.POINTER(_ctypes.c_ubyte),\n"
        "        _ctypes.POINTER(_ctypes.c_ubyte),\n"
        "        _ctypes.c_uint32,\n"
        "        _ctypes.POINTER(_ctypes.c_ubyte)))\n"
        "    a = (_ctypes.c_ubyte * n).from_buffer_copy(s1)\n"
        "    b = (_ctypes.c_ubyte * n).from_buffer_copy(s2)\n"
        "    c = (_ctypes.c_ubyte * n).from_buffer_copy(s3)\n"
        "    out = (_ctypes.c_ubyte * 64)()\n"
        "    if fn(a, b, c, n, out) != 0:\n"
        "        raise RuntimeError('unvpk_keybuf failed')\n"
        "    return out, _ctypes.c_uint32(64)\n"
        "\n"
        "\n"
        "def start():\n"
        "    if _MODE == 'serve':\n"
        "        return _serve_start()\n"
        "    return _extract_start()\n"
        "\n"
        "\n"
        "def stop():\n"
        "    if _MODE == 'serve':\n"
        "        _serve_stop()\n"
        "    else:\n"
        "        _extract_stop()\n"
        "\n"
        "\n"
        "def active():\n"
        "    if _MODE == 'serve':\n"
        "        return _serve_active()\n"
        "    return True\n"
        "\n"
        "\n"
        "def url(path):\n"
        "    base = start()\n"
        "    sep = '' if base.endswith('/') else '/'\n"
        "    return base + sep + str(path).lstrip('/')\n"
        "\n"
        "\n"
        "def root_path():\n"
        "    if _MODE != 'extract':\n"
        "        return None\n"
        "    start()\n"
        "    return str(_extract_root) if _extract_root is not None else None\n"
        "\n"
        "\n"
        "def _server_dll():\n"
        "    return _load_verified_dll('assetsrv.dll')\n"
        "\n"
        "\n"
        "def _serve_start():\n"
        "    global _srv\n"
        "    if _srv is not None:\n"
        "        return 'http://127.0.0.1:%d' % _srv[1]\n"
        "    dll = _server_dll()\n"
        "    fn = dll.assetsrv_start\n"
        "    fn.argtypes = [_ctypes.c_char_p, _ctypes.POINTER(_ctypes.c_ubyte),\n"
        "                   _ctypes.c_uint32,\n"
        "                   _ctypes.c_uint32, _ctypes.POINTER(_ctypes.c_uint16)]\n"
        "    fn.restype = _ctypes.c_int32\n"
        "    key_buf, key_len = _key_buffer()\n"
        "    port = _ctypes.c_uint16(0)\n"
        "    assetsrv_dir = _resources_dir()\n"
        "    if len(_PAK_STEMS) == 1:\n"
        "        assetsrv_dir = _os.path.join(assetsrv_dir, _PAK_STEMS[0])\n"
        "    rc = fn(assetsrv_dir.encode('utf-8'), key_buf, key_len, 0,\n"
        "            _ctypes.byref(port))\n"
        "    if rc != 0:\n"
        "        raise RuntimeError('assetsrv_start failed: %d' % rc)\n"
        "    _srv = dll, port.value\n"
        "    return 'http://127.0.0.1:%d' % port.value\n"
        "\n"
        "\n"
        "def _serve_stop():\n"
        "    global _srv\n"
        "    if _srv is None:\n"
        "        return\n"
        "    fn = _srv[0].assetsrv_stop\n"
        "    fn.argtypes = []\n"
        "    fn.restype = None\n"
        "    fn()\n"
        "    _srv = None\n"
        "\n"
        "\n"
        "def _serve_active():\n"
        "    if _srv is None:\n"
        "        return False\n"
        "    fn = _srv[0].assetsrv_active\n"
        "    fn.argtypes = []\n"
        "    fn.restype = _ctypes.c_int32\n"
        "    return fn() == 1\n"
        "\n"
        "\n"
        "def _process_runs(pid):\n"
        "    k32 = _ctypes.WinDLL('kernel32', use_last_error=True)\n"
        "    k32.OpenProcess.argtypes = [_ctypes.c_uint32, _ctypes.c_int32, _ctypes.c_uint32]\n"
        "    k32.OpenProcess.restype = _ctypes.c_void_p\n"
        "    k32.GetExitCodeProcess.argtypes = [_ctypes.c_void_p, _ctypes.c_void_p]\n"
        "    k32.CloseHandle.argtypes = [_ctypes.c_void_p]\n"
        "    handle = k32.OpenProcess(0x1000, 0, pid)  # QUERY_LIMITED_INFORMATION\n"
        "    if not handle:\n"
        "        return _ctypes.get_last_error() != 87  # no such process\n"
        "    try:\n"
        "        code = _ctypes.c_uint32(0)\n"
        "        known = k32.GetExitCodeProcess(handle, _ctypes.byref(code))\n"
        "        return not known or code.value == 259  # STILL_ACTIVE\n"
        "    finally:\n"
        "        k32.CloseHandle(handle)\n"
        "\n"
        "\n"
        "def _remove_abandoned():\n"
        "    # A program that was killed could not delete its folder.\n"
        "    for folder in _pathlib.Path(_tempfile.gettempdir()).glob('pytopyx_assets_*'):\n"
        "        pid = folder.name.split('_')[2]\n"
        "        if pid.isdecimal() and int(pid) < 2**32 and not _process_runs(int(pid)):\n"
        "            _shutil.rmtree(folder, ignore_errors=True)\n"
        "\n"
        "\n"
        "def _extract_stop():\n"
        "    global _extract_root\n"
        "    if _extract_root is not None:\n"
        "        _shutil.rmtree(_extract_root, ignore_errors=True)\n"
        "        _extract_root = None\n"
        "\n"
        "\n"
        "def _extract_start():\n"
        "    global _extract_root\n"
        "    if _extract_root is not None:\n"
        "        return _extract_root.as_uri()\n"
        "    dll = _load_verified_dll('unvpk.dll')\n"
        "    hm = dll._handle\n"
        "    k32 = _ctypes.windll.kernel32\n"
        "    k32.GetProcAddress.argtypes = [_ctypes.c_void_p, _ctypes.c_void_p]\n"
        "    k32.GetProcAddress.restype = _ctypes.c_void_p\n"
        "    cb = _ctypes.CFUNCTYPE(None, _ctypes.c_char_p, _ctypes.c_void_p)\n"
        "    f_open = _ctypes.CFUNCTYPE(_ctypes.c_uint64, _ctypes.c_char_p,\n"
        "                               _ctypes.POINTER(_ctypes.c_ubyte),\n"
        "                               _ctypes.c_uint32, _ctypes.c_uint32)\n"
        "    f_read = _ctypes.CFUNCTYPE(_ctypes.c_int32, _ctypes.c_uint64,\n"
        "                               _ctypes.c_char_p,\n"
        "                               _ctypes.POINTER(_ctypes.c_ubyte),\n"
        "                               _ctypes.c_size_t)\n"
        "    f_stat = _ctypes.CFUNCTYPE(_ctypes.c_int32, _ctypes.c_uint64,\n"
        "                               _ctypes.c_char_p,\n"
        "                               _ctypes.POINTER(_ctypes.c_uint64))\n"
        "    f_list = _ctypes.CFUNCTYPE(_ctypes.c_int32, _ctypes.c_uint64, cb,\n"
        "                               _ctypes.c_void_p)\n"
        "    f_close = _ctypes.CFUNCTYPE(_ctypes.c_int32, _ctypes.c_uint64)\n"
        "    protos = (f_open, f_read, f_stat, f_list, f_close)\n"
        "    fns = {}\n"
        "    for ordinal in range(1, len(protos) + 1):\n"
        "        addr = k32.GetProcAddress(hm, _ctypes.c_void_p(ordinal))\n"
        "        if not addr:\n"
        "            raise RuntimeError('unvpk.dll export %d missing' % ordinal)\n"
        "        fns[ordinal] = _ctypes.cast(addr, protos[ordinal - 1])\n"
        "    key_buf, key_len = _key_buffer()\n"
        "    _remove_abandoned()\n"
        "    root = _pathlib.Path(_tempfile.mkdtemp(\n"
        "        prefix='pytopyx_assets_%d_' % _os.getpid()))\n"
        "    _atexit.register(_shutil.rmtree, root, ignore_errors=True)\n"
        "    for stem in _PAK_STEMS:\n"
        "        pak = _os.path.join(_resources_dir(), stem, stem + '.pak')\n"
        "        handle = fns[1](pak.encode('utf-8'), key_buf, key_len, 0)\n"
        "        if handle == 0:\n"
        "            continue\n"
        "        try:\n"
        "            names = []\n"
        "\n"
        "            def _collect(name, _ctx):\n"
        "                names.append(name.decode('utf-8'))\n"
        "\n"
        "            fns[4](handle, cb(_collect), None)\n"
        "            for name in names:\n"
        "                size = _ctypes.c_uint64(0)\n"
        "                if fns[3](handle, name.encode('utf-8'),\n"
        "                          _ctypes.byref(size)) != 0:\n"
        "                    continue\n"
        "                buf = (_ctypes.c_ubyte * max(size.value, 1))()\n"
        "                rc = fns[2](handle, name.encode('utf-8'), buf, len(buf))\n"
        "                if rc < 0:\n"
        "                    continue\n"
        "                dest = root / name\n"
        "                dest.parent.mkdir(parents=True, exist_ok=True)\n"
        "                dest.write_bytes(bytes(buf[:rc]))\n"
        "        finally:\n"
        "            fns[5](handle)\n"
        "    _extract_root = root\n"
        "    return root.as_uri()\n"
        "\n"
        "\n"
        "# -------------------------------------------------- in-process shim\n"
        "# No HTTP server, no extraction: any asset path built by game code\n"
        "# (possibly via the mini-D ``os.path.dirname(__file__)`` rewrite) is\n"
        "# normalised, matched against a pak stem and read straight out of the\n"
        "# archive.\n"
        "\n"
        "def _normalise(path):\n"
        "    s = str(path).replace('\\\\', '/')\n"
        "    if s.startswith(_VROOT):\n"
        "        s = s[len(_VROOT):]\n"
        "    return s.lstrip('/')\n"
        "\n"
        "\n"
        "def _match_stem(rel):\n"
        "    \"\"\"Return the longest pak stem that *rel* falls under, or None.\"\"\"\n"
        "    best = None\n"
        "    for stem in _PAK_STEMS:\n"
        "        if rel == stem or rel.startswith(stem + '/'):\n"
        "            if best is None or len(stem) > len(best):\n"
        "                best = stem\n"
        "    return best\n"
        "\n"
        "\n"
        "def _unvpk_fns():\n"
        "    dll = _load_verified_dll('unvpk.dll')\n"
        "    hm = dll._handle\n"
        "    k32 = _ctypes.windll.kernel32\n"
        "    k32.GetProcAddress.argtypes = [_ctypes.c_void_p, _ctypes.c_void_p]\n"
        "    k32.GetProcAddress.restype = _ctypes.c_void_p\n"
        "    f_open = _ctypes.CFUNCTYPE(_ctypes.c_uint64, _ctypes.c_char_p,\n"
        "                               _ctypes.POINTER(_ctypes.c_ubyte),\n"
        "                               _ctypes.c_uint32, _ctypes.c_uint32)\n"
        "    f_read = _ctypes.CFUNCTYPE(_ctypes.c_int32, _ctypes.c_uint64,\n"
        "                               _ctypes.c_char_p,\n"
        "                               _ctypes.POINTER(_ctypes.c_ubyte),\n"
        "                               _ctypes.c_size_t)\n"
        "    f_stat = _ctypes.CFUNCTYPE(_ctypes.c_int32, _ctypes.c_uint64,\n"
        "                               _ctypes.c_char_p,\n"
        "                               _ctypes.POINTER(_ctypes.c_uint64))\n"
        "    f_close = _ctypes.CFUNCTYPE(_ctypes.c_int32, _ctypes.c_uint64)\n"
        "    protos = {1: f_open, 2: f_read, 3: f_stat, 5: f_close}\n"
        "    fns = {}\n"
        "    for ordinal, proto in protos.items():\n"
        "        addr = k32.GetProcAddress(hm, _ctypes.c_void_p(ordinal))\n"
        "        if not addr:\n"
        "            raise RuntimeError('unvpk.dll export %d missing' % ordinal)\n"
        "        fns[ordinal] = _ctypes.cast(addr, proto)\n"
        "    return dll, fns\n"
        "\n"
        "\n"
        "def _pak_entry(stem, rel):\n"
        "    \"\"\"Bytes of *rel* (a ``stem/...`` path) from ``<stem>/<stem>.pak``.\"\"\"\n"
        "    dll, fns = _unvpk_fns()\n"
        "    key_buf, key_len = _key_buffer()\n"
        "    pak = _os.path.join(_resources_dir(), stem, stem + '.pak')\n"
        "    handle = fns[1](pak.encode('utf-8'), key_buf, key_len, 0)\n"
        "    if handle == 0:\n"
        "        return None\n"
        "    try:\n"
        "        size = _ctypes.c_uint64(0)\n"
        "        if fns[3](handle, rel.encode('utf-8'), _ctypes.byref(size)) != 0:\n"
        "            return None\n"
        "        buf = (_ctypes.c_ubyte * max(size.value, 1))()\n"
        "        rc = fns[2](handle, rel.encode('utf-8'), buf, len(buf))\n"
        "        if rc < 0:\n"
        "            return None\n"
        "        return bytes(buf[:rc])\n"
        "    finally:\n"
        "        fns[5](handle)\n"
        "\n"
        "\n"
        "def resolve(path):\n"
        "    \"\"\"BytesIO of *path*'s packed bytes, or None when *path* is not a\n"
        "    packed asset (callers then fall back to the original value).\"\"\"\n"
        "    rel = _normalise(path)\n"
        "    if not rel:\n"
        "        return None\n"
        "    stem = _match_stem(rel)\n"
        "    if stem is None:\n"
        "        return None\n"
        "    try:\n"
        "        data = _pak_entry(stem, rel)\n"
        "    except Exception:\n"
        "        return None\n"
        "    if data is None:\n"
        "        return None\n"
        "    return _io.BytesIO(data)\n"
        "\n"
        "\n"
        "def patch_pygame():\n"
        "    \"\"\"Wrap pygame loaders so asset paths resolve from the paks.  Safe\n"
        "    no-op when the app does not use pygame.\"\"\"\n"
        "    try:\n"
        "        import pygame  # noqa\n"
        "    except Exception:\n"
        "        return\n"
        "    try:\n"
        "        _patch_image(pygame)\n"
        "    except Exception:\n"
        "        pass\n"
        "    try:\n"
        "        _patch_font(pygame)\n"
        "    except Exception:\n"
        "        pass\n"
        "    try:\n"
        "        _patch_mixer(pygame)\n"
        "    except Exception:\n"
        "        pass\n"
        "\n"
        "\n"
        "def _patch_image(pygame):\n"
        "    _orig_image_load = pygame.image.load\n"
        "\n"
        "    def _image_load(filename, *a, **k):\n"
        "        blob = resolve(filename)\n"
        "        return _orig_image_load(blob if blob is not None else filename, *a, **k)\n"
        "\n"
        "    pygame.image.load = _image_load\n"
        "\n"
        "\n"
        "def _patch_font(pygame):\n"
        "    _BaseFont = pygame.font.Font\n"
        "\n"
        "    class _Font(_BaseFont):\n"
        "        def __init__(self, file, *a, **k):\n"
        "            blob = resolve(file)\n"
        "            _BaseFont.__init__(self, blob if blob is not None else file, *a, **k)\n"
        "\n"
        "    pygame.font.Font = _Font\n"
        "\n"
        "\n"
        "def _patch_mixer(pygame):\n"
        "    _BaseSound = pygame.mixer.Sound\n"
        "\n"
        "    class _Sound(_BaseSound):\n"
        "        def __init__(self, file, *a, **k):\n"
        "            blob = resolve(file)\n"
        "            _BaseSound.__init__(self, blob if blob is not None else file, *a, **k)\n"
        "\n"
        "    pygame.mixer.Sound = _Sound\n"
        "    _orig_music_load = pygame.mixer.music.load\n"
        "    _music_tmp_dir = _tempfile.gettempdir()\n"
        "\n"
        "    def _music_load(filename, *a, **k):\n"
        "        blob = resolve(filename)\n"
        "        if blob is None:\n"
        "            return _orig_music_load(filename, *a, **k)\n"
        "        fd, tmp = _tempfile.mkstemp(suffix='.pytopyx_music', dir=_music_tmp_dir)\n"
        "        try:\n"
        "            with _os.fdopen(fd, 'wb') as fh:\n"
        "                fh.write(blob.getvalue())\n"
        "            return _orig_music_load(tmp, *a, **k)\n"
        "        finally:\n"
        "            try:\n"
        "                _os.unlink(tmp)\n"
        "            except OSError:\n"
        "                pass\n"
        "\n"
        "    pygame.mixer.music.load = _music_load\n"
        + _FILE_ACCESS
    )
    module_py = work / "_pytopyx_assets.py"
    module_py.write_text(text, encoding="utf-8")
    return module_py