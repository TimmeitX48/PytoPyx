"""Download and manage third-party Python libraries for PytoPyx builds.

PytoPyx ships libraries statically: an ``embed`` build copies every module it
can reach from its search dirs into ``_libs\\``.  This module is the "install"
side.  It queries the PyPI JSON API, picks wheels compatible with the running
interpreter/platform, unpacks them into a shared cache directory and records
them in a small manifest.  Every ``embed`` build auto-includes that directory,
so a one-time fetch is enough to build an app against e.g. ``pywebview``
(``import webview``) or ``pythonnet`` (``import clr``).

Stdlib-only on purpose: it must keep working inside the packaged
``pytopyx.exe``, where there is no pip / C compiler.

Layout
------
Installed packages live flat in the libs root directory (exactly like a
site-packages folder), so the embed dependency graph can resolve them the same
way it resolves any Python search dir.  The manifest ``pytopyx-libs.json`` next
to them records, per distribution, the version, checksum and the list of files
that belong to it (for clean ``remove``/``upgrade``).

The libs root is
``$PYTOPYX_LIBS_DIR`` when set, else ``%LOCALAPPDATA%\\pytopyx\\libs``.

Usage::

    pytopyx install webview clr
    pytopyx install "pythonnet~=3.2"
    pytopyx libs list | remove <name...> | upgrade <name...>
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import platform
import posixpath
import re
import shutil
import socket
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence

DEFAULT_INDEX = "https://pypi.org"
LIBS_ENVVAR = "PYTOPYX_LIBS_DIR"
MANIFEST = "pytopyx-libs.json"
_TIMEOUT = 60.0
_UA = "pytopyx-libsdl/1.0 (+https://github.com/TimmeitX48/PytoPyx)"
_ON_PROGRESS: "Optional[Callable[[str, str], None]]" = None

# A lock file serialises the mutating operations (fetch / remove / upgrade) so
# concurrent CLI builds cannot clobber each other's manifest or half-extracted
# files.  It is best-effort: a crashed holder is detected by its dead pid, by
# an absurdly old lock file, or simply waits out _LOCK_WAIT.
_LOCKS_DIR = ".pytopyx"
_LOCK_FILE = "libs.lock"
_LOCK_STALE = 300.0
_LOCK_WAIT = 60.0
_LOCK_RETRY = 0.25
# leftovers from a killed process are swept on the next install once they age
# past this threshold
_STALE_TEMP = 3600.0

# Import name / dist name pairs for packages whose top-level import does not
# match the PyPI distribution name.  PyPI itself is queried with the canonical
# lowercase dist name; aliases let `pytopyx install clr` mean pythonnet.
_IMPORT_ALIASES = {
    "clr": "pythonnet",
    "webview": "pywebview",
    "PIL": "pillow",
    "cv2": "opencv-python",
    "yaml": "pyyaml",
    "bs4": "beautifulsoup4",
    "dateutil": "python-dateutil",
    "skimage": "scikit-image",
    "serial": "pyserial",
    "zmq": "pyzmq",
    "psycopg2": "psycopg2-binary",
    "lz4": "lz4",
}

# Runtime prerequisites worth hinting at on the target machine.
_RUNTIME_HINTS = {
    "pythonnet": "pythonnet needs the .NET runtime (or Mono) on the target machine",
    "pywebview": "pywebview renders via the Edge WebView2 runtime (preinstalled on Win11)",
}


class LibsError(RuntimeError):
    """Raised when a library cannot be resolved, downloaded or unpacked."""


# ----------------------------------------------------------------------
# location / manifest
# ----------------------------------------------------------------------


def libs_dir() -> Path:
    """Root directory that holds installed packages (site-packages layout)."""
    env = os.environ.get(LIBS_ENVVAR, "").strip()
    if env:
        return Path(env)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "pytopyx" / "libs"


def manifest_path() -> Path:
    return libs_dir() / MANIFEST


def layout() -> dict:
    """Read the manifest, returning ``{"target": ..., "packages": {...}}``.

    Missing/corrupt manifest yields an empty one (an install always re-creates
    it), never an exception, so builds degrade gracefully on disk issues.
    """
    try:
        data = json.loads(manifest_path().read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("packages"), dict):
            return data
    except (OSError, ValueError) as exc:
        if manifest_path().exists() and not isinstance(exc, OSError):
            sys.stderr.write(
                f"warning: {MANIFEST} is corrupt and will be rewritten "
                f"on the next install ({exc})\n"
            )
    return {"target": _target(), "packages": {}}


def _write_layout(layout_data: dict) -> None:
    p = manifest_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(layout_data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(p)


def _lock_path() -> Path:
    root = libs_dir()
    lock_dir = root / _LOCKS_DIR
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / _LOCK_FILE


def _lock_owner(lock: Path) -> "Optional[int]":
    try:
        head = lock.read_text(encoding="utf-8").strip()
        return int(head.splitlines()[0])
    except (OSError, ValueError, IndexError):
        return None


def _lock_broken(lock: Path) -> bool:
    """True when the lock is safe to break: old enough, or its owner died."""
    try:
        if time.time() - lock.stat().st_mtime > _LOCK_STALE:
            return True
    except OSError:
        return False
    owner = _lock_owner(lock)
    if owner is None or owner == os.getpid():
        return False
    try:
        os.kill(owner, 0)
    except ProcessLookupError:
        return True
    except (PermissionError, OSError, ValueError):
        return False
    else:
        return False


def _libs_lock(root: Path) -> bool:
    """Take the install lock, returning True when this process owns it.

    Waits up to ``_LOCK_WAIT`` seconds for a live holder, breaks locks whose
    owner died or that went stale, and degrades to unlocked operation when the
    filesystem itself is broken.
    """
    lock = root / _LOCKS_DIR / _LOCK_FILE
    try:
        (root / _LOCKS_DIR).mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    deadline = time.monotonic() + _LOCK_WAIT
    while True:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if _lock_broken(lock):
                try:
                    lock.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if time.monotonic() >= deadline:
                owner = _lock_owner(lock)
                raise LibsError(
                    f"another pytopyx process is installing libraries "
                    f"(lock {lock}, pid {owner or 'unknown'}); retry when it finishes"
                )
            time.sleep(_LOCK_RETRY)
            continue
        except OSError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"{os.getpid()}\n")
        return True


def _release_lock() -> None:
    try:
        _lock_path().unlink(missing_ok=True)
    except OSError:
        pass


def _clean_stale_temp(root: Path) -> None:
    """Sweep leftover ``.dl-*``/``.tmp-*`` downloads from killed processes.

    Only files older than ``_STALE_TEMP`` are touched; fresh ones (a concurrent
    run) are left to their owner.  Runs under the install lock.
    """
    now = time.time()
    for pattern in (".dl-*", ".tmp-*"):
        for p in root.glob(pattern):
            try:
                if now - p.stat().st_mtime <= _STALE_TEMP:
                    continue
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink(missing_ok=True)
            except OSError:
                pass
    try:
        tmp = root / f"{MANIFEST}.tmp"
        if tmp.exists() and now - tmp.stat().st_mtime > _STALE_TEMP:
            tmp.unlink(missing_ok=True)
    except OSError:
        pass


def installed_dir() -> "Optional[Path]":
    """The libs root when it currently holds any package, else None."""
    if layout()["packages"]:
        d = libs_dir()
        if d.is_dir():
            return d
    return None


def list_installed() -> dict:
    """Return ``{dist: {"version": ..., "sha256": ...}}`` (manifest-backed)."""
    return {
        d: {"version": p.get("version", ""), "sha256": p.get("sha256", "")}
        for d, p in layout()["packages"].items()
    }


def manifest_digest() -> str:
    """SHA-256 of the manifest file ('' when absent).  Used to invalidate the
    cached dependency graph when installed libraries change."""
    try:
        return hashlib.sha256(manifest_path().read_bytes()).hexdigest()
    except OSError:
        return ""


def import_to_dist(name: str) -> str:
    """Map a top-level import name to its PyPI distribution name."""
    base = name.split(".", 1)[0]
    alias = _IMPORT_ALIASES.get(base)
    return alias or base


# ----------------------------------------------------------------------
# compatibility checks (tags, markers, version specifiers)
# ----------------------------------------------------------------------


def _target() -> dict:
    minor = sys_minor()
    if os.name == "nt":
        plat = {
            "amd64": "win_amd64",
            "x86_64": "win_amd64",
            "x86": "win32",
            "i386": "win32",
            "arm64": "win_arm64",
        }.get(platform.machine().lower(), "win_amd64")
    elif sys.platform.startswith("darwin"):
        plat = "macosx"
    else:
        plat = sys.platform
    return {"python": f"cp{minor}", "platform": plat}


def sys_minor() -> str:
    return f"{sys.version_info.major}{sys.version_info.minor}"


def _platform_ok(plat: str) -> bool:
    """True when *plat* is 'any' or matches the running OS family."""
    p = (plat or "").lower()
    if not p or p == "any":
        return True
    if os.name == "nt":
        return p.startswith("win")
    if sys.platform.startswith("darwin"):
        return p.startswith("macosx")
    if sys.platform.startswith("linux"):
        return p.startswith("linux") or p.startswith("manylinux") or p.startswith("musllinux")
    return p.startswith(sys.platform)


def _pair_score(py: str, abi: str):
    """Score a single (python, abi) tag pair; None when incompatible.

    Higher wins.  cp-specific pairs outrank the generic ``py3`` tags so that
    e.g. ``pythonnet``'s real compiled wheel beats its ``py3-none-any``
    metawheel."""
    own = f"cp{sys_minor()}"
    score = 0
    if py == own and abi == own:
        score = 130  # cp312-cp312
    elif py == own and abi == "abi3":
        score = 120  # cp312-abi3
    elif py == own and abi == "none":
        score = 110  # cp312-none
    elif abi == "abi3" and re.fullmatch(r"cp3\d+", py) and (
            int(py[3:]) < int(own[3:])):
        score = 105  # older stable-ABI wheels run on newer interpreters
    elif py == "py3" and abi == "none":
        score = 85  # py3-none
    elif py == "py3" and abi == "abi3":
        score = 90
    elif py in ("py2.py3", "py2.py3.py30") and abi == "none":
        score = 40
    return score or None


def _plat_bonus(plats) -> int:
    """Small preference for the exact platform tag (win_amd64 over win32/any
    when identical python/abi wheels compete)."""
    target = _target()["platform"]
    best = 5
    for q in plats:
        if q == target:
            best = max(best, 20)
        elif q != "any":
            best = max(best, 15)
    return best


def _compat_score(py: str, abi: str, plat: str):
    """Wheel compatibility score for this interpreter/platform; None when the
    wheel cannot run here.  Higher wins.  Python/abi/platform tags may carry
    multiple dot-separated alternatives (e.g. ``cp310.cp311.cp312``)."""
    plats = (plat or "").lower().split(".")
    if not any([_platform_ok(p) for p in plats]):
        return None
    best = None
    for p in (py or "").lower().split("."):
        for a in (abi or "").lower().split("."):
            s = _pair_score(p, a)
            if s is not None and (best is None or s > best):
                best = s
    return best + _plat_bonus(plats) if best is not None else None


def _wheel_tags(filename: str) -> tuple:
    """Return (py, abi, plat) for *filename*; () when it is not a plain wheel."""
    if not filename.endswith(".whl"):
        return ()
    base = filename[:-4]
    parts = base.split("-")
    if len(parts) < 5:
        return ()
    return parts[-3], parts[-2], parts[-1]


# ---- version specifiers (mini-PEP 440) ---------------------------------


_VERSION = re.compile(
    r"v?(?:(?P<epoch>\d+)!)?(?P<release>\d+(?:\.\d+)*)"
    r"(?:[-_.]?(?P<pre>alpha|a|beta|b|preview|pre|c|rc)[-_.]?(?P<pre_n>\d*))?"
    r"(?P<post>-(?P<post_n1>\d+)|[-_.]?(?:post|rev|r)[-_.]?(?P<post_n2>\d*))?"
    r"(?P<dev>[-_.]?dev[-_.]?(?P<dev_n>\d*))?"
    r"(?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?",
    re.IGNORECASE,
)
_PRE = {"alpha": "a", "beta": "b", "c": "rc", "pre": "rc", "preview": "rc"}


def _ver_parts(v: str) -> tuple:
    """Sort key of a version in PEP 440 order; other strings sort first."""
    v = (v or "").strip()
    m = _VERSION.fullmatch(v)
    if m is None:
        return (-1, (), (v, 0), 0, 0, "")
    release = [int(n) for n in m["release"].split(".")]
    while release and release[-1] == 0:
        release.pop()
    if m["pre"]:
        pre = m["pre"].lower()
        stage = (_PRE.get(pre, pre), int(m["pre_n"] or 0))
    elif m["dev"] and not m["post"]:
        stage = ("", 0)  # 1.0.dev1 precedes 1.0a1
    else:
        stage = ("z", 0)
    post = int(m["post_n1"] or m["post_n2"] or 0) if m["post"] else -1
    dev = int(m["dev_n"] or 0) if m["dev"] else float("inf")
    return (int(m["epoch"] or 0), tuple(release), stage, post, dev, m["local"] or "")


def _cmp(a: str, b: str) -> int:
    ka, kb = _ver_parts(a), _ver_parts(b)
    if ka == kb:
        return 0
    return -1 if ka < kb else 1


def _satisfies(spec: str, ver: str) -> bool:
    """Evaluate a comma-separated PEP 440 specifier (subset) against *ver*."""
    spec = (spec or "").strip()
    if not spec or spec == "*":
        return True
    for part in re.split(r"[,;]", spec):
        part = part.strip().strip("()")
        if not part:
            continue
        m = re.search(r"([<>]=?|==|!=|~=)\s*([0-9][^\s,;()]*)", part)
        if not m:
            continue
        op, wanted = m.group(1), m.group(2).strip()
        if op not in ("==", "!=") and wanted.endswith(".*"):
            wanted = wanted[:-2]  # ">=3.6.*" of old packages
        if op == "~=":
            toks = wanted.split(".")
            if _cmp(wanted, ver) > 0:
                return False
            # All but the last number is fixed: ~=3.2 is <4, ~=3.2.1 is <3.3.
            fixed = [int(t) for t in toks[:-1] if t.isdigit()] or [int(re.match(r"\d+", toks[0])[0])]
            if _ver_parts(ver)[1] >= (*fixed[:-1], fixed[-1] + 1):
                return False
        elif op == "==":
            if wanted.endswith(".*"):
                if not f"{ver}.".startswith(wanted[:-1]):
                    return False
            elif _cmp(wanted, ver) != 0:
                return False
        elif op == "!=":
            if wanted.endswith(".*"):
                if f"{ver}.".startswith(wanted[:-1]):
                    return False
            elif _cmp(wanted, ver) == 0:
                return False
        elif op == ">=" and _cmp(ver, wanted) < 0:
            return False
        elif op == "<=" and _cmp(ver, wanted) > 0:
            return False
        elif op == ">" and _cmp(ver, wanted) <= 0:
            return False
        elif op == "<":
            if _cmp(ver, wanted) >= 0:
                return False
            # PEP 440: "<2.0" does not mean 2.0rc1.
            if (_is_prerelease(ver) and not _is_prerelease(wanted)
                    and _ver_parts(ver)[:2] == _ver_parts(wanted)[:2]):
                return False
    return True


def _python_version() -> str:
    return ".".join(map(str, sys.version_info[:3]))


def _python_ok(upload: dict) -> bool:
    """Does the file *upload* of an index work with this Python?"""
    return _satisfies(upload.get("requires_python") or "", _python_version())


# ---- environment markers -------------------------------------------------


_MARKER_TOKEN = re.compile(
    r"""\s*(?:(?P<op>[()]|===|[=!<>~]=|[<>]|(?:and|or|not|in)\b)"""
    r"""|'(?P<single>[^']*)'|"(?P<double>[^"]*)"|(?P<name>[A-Za-z_][\w.]*))"""
)
_VERSION_LIKE = {"python_version", "python_full_version", "implementation_version"}
_REVERSED = {"<": ">", ">": "<", "<=": ">=", ">=": "<="}


def _marker_value(n: str) -> "Optional[str]":
    """Value of the variable *n*, None if there is no such variable."""
    if n == "extra":
        return "\x00-none\x00"  # never equal to a real extra
    if n == "python_version":
        return f"{sys.version_info.major}.{sys.version_info.minor}"
    if n == "python_full_version":
        return platform.python_version()
    if n == "os_name":
        return os.name
    if n == "sys_platform":
        return sys.platform
    if n == "platform_system":
        return platform.system()
    if n == "platform_machine":
        return platform.machine()
    if n == "platform_release":
        return platform.release()
    if n == "platform_version":
        return platform.version()
    if n in ("implementation_name", "implementation_version"):
        if n.endswith("version"):
            return _python_version()
        return sys.implementation.name
    if n == "platform_python_implementation":
        return platform.python_implementation()
    return None


class _Marker:
    """Evaluates the condition of a dependency (PEP 508)."""

    def __init__(self, text: str) -> None:
        self.tokens: "list[tuple[str, str]]" = []
        at, text = 0, text.rstrip()
        while at < len(text):
            m = _MARKER_TOKEN.match(text, at)
            if m is None:
                raise ValueError(text)
            self.tokens.append((m.lastgroup or "", m[m.lastgroup or 0]))
            at = m.end()

    def _take(self, *ops: str) -> str:
        """The next token if it is one of *ops*, else an empty string."""
        if self.tokens and self.tokens[0][0] == "op" and self.tokens[0][1] in ops:
            return self.tokens.pop(0)[1]
        return ""

    def value(self) -> bool:
        out = self.any_of()
        if self.tokens:
            raise ValueError(self.tokens)
        return out

    def any_of(self) -> bool:
        out = self.all_of()
        while self._take("or"):
            out = self.all_of() or out
        return out

    def all_of(self) -> bool:
        out = self.one()
        while self._take("and"):
            out = self.one() and out
        return out

    def one(self) -> bool:
        if self._take("("):
            out = self.any_of()
            if not self._take(")"):
                raise ValueError("missing )")
            return out
        left = self._operand()
        op = self._take("===", "==", "!=", ">=", "<=", "~=", ">", "<", "in", "not")
        if not op or op == "not" and not self._take("in"):
            raise ValueError("missing operator")
        return _compare_marker(left, op, self._operand())

    def _operand(self) -> "tuple[str, str]":
        if not self.tokens or self.tokens[0][0] == "op":
            raise ValueError("missing operand")
        return self.tokens.pop(0)


def _compare_marker(left: "tuple[str, str]", op: str, right: "tuple[str, str]") -> bool:
    values = [_marker_value(text) if kind == "name" else text for kind, text in (left, right)]
    a, b = values
    if a is None or b is None:
        return True  # an unknown variable
    if op in ("in", "not"):
        return (a in b) == (op == "in")
    op = "==" if op == "===" else op
    versions = not {left[1], right[1]}.isdisjoint(_VERSION_LIKE)
    if versions or op not in ("==", "!=") and _VERSION.fullmatch(a) and _VERSION.fullmatch(b):
        if right[0] == "name":
            a, op, b = b, _REVERSED.get(op, op), a
        return _satisfies(op + b, a)
    return {
        "==": a == b, "!=": a != b, "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b,
    }.get(op, True)


def env_marker(marker: str) -> bool:
    """True when a dependency marked *marker* applies to this environment.

    Unknown variables and conditions that cannot be read count as true;
    ``extra == ...`` never is (we never install extras).
    """
    marker = (marker or "").strip()
    if not marker:
        return True
    try:
        return _Marker(marker).value()
    except ValueError:
        return True


# ----------------------------------------------------------------------
# network
# ----------------------------------------------------------------------


#: What a connection that breaks off may raise besides URLError.
_BROKEN = (TimeoutError, socket.timeout, ConnectionError, http.client.HTTPException)


def _http_json(url: str) -> "tuple[dict, bytes]":
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        raise LibsError(f"server error {exc.code} for {url}") from exc
    except urllib.error.URLError as exc:
        raise LibsError(f"cannot reach {url}: {exc.reason}") from exc
    except _BROKEN as exc:
        raise LibsError(f"cannot reach {url}: {exc or type(exc).__name__}") from exc
    try:
        return json.loads(body), body
    except ValueError as exc:
        raise LibsError(f"invalid JSON from {url}") from exc


def _fetch_json(index: str, dist: str) -> dict:
    url = f"{index.rstrip('/')}/pypi/{dist}/json"
    data, _ = _http_json(url)
    if not isinstance(data, dict):
        raise LibsError(f"unexpected PyPI response for {dist}")
    return data


def _download(url: str, dest: Path, expected_sha: "Optional[str]" = None) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    h = hashlib.sha256()
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp, open(dest, "wb") as fh:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                h.update(chunk)
                fh.write(chunk)
    except urllib.error.HTTPError as exc:
        raise LibsError(f"server error {exc.code} for {url}") from exc
    except urllib.error.URLError as exc:
        raise LibsError(f"cannot reach {url}: {exc.reason}") from exc
    except _BROKEN as exc:
        raise LibsError(f"cannot reach {url}: {exc or type(exc).__name__}") from exc
    if expected_sha and h.hexdigest() != expected_sha:
        raise LibsError(f"checksum mismatch for {url}")


# ----------------------------------------------------------------------
# wheel unpack
# ----------------------------------------------------------------------


@contextmanager
def _staging(root: Path, dist: str) -> "Iterator[Path]":
    """An empty folder next to the libraries for unpacking *dist*."""
    tmp = root / f".tmp-{dist}-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        yield tmp
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _unpack_wheel(wheel_path: Path, tmp: Path, dist: str, version: str) -> tuple:
    """Extract *wheel_path* into *tmp* (flat site-packages layout).

    Returns ``(files, dist_info)`` where *files* are the relative paths written
    and *dist_info* is the ``<dist>-<version>.dist-info`` directory name.
    """
    files = []
    with zipfile.ZipFile(wheel_path) as zf:
        names = zf.namelist()
        dist_info = next(
            iter([n for n in names if re.match(r"^[^/]+\.dist-info/$", n)]),
            f"{dist}-{version}.dist-info/",
        ).rstrip("/")
        for item in names:
            zi = zf.getinfo(item)
            n = posixpath.normpath(item.replace("\\", "/"))
            if not n or n.startswith("..") or posixpath.isabs(n) or zi.is_dir():
                continue
            mm = re.match(r"^[^/]+\.data/(purelib|platlib|scripts|data)/(.*)$", n)
            if mm:
                if mm.group(1) in ("scripts", "data"):
                    continue
                n = mm.group(2)
                if not n:
                    continue
            target = tmp / n
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(zi) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            files.append(n)
    return files, dist_info


def _replace_files(root: Path, tmp: Path, files: "Sequence[str]", old: "Sequence[str]") -> None:
    """Move *files* from *tmp* to *root* in place of the *old* ones.  If that
    fails, everything is as before."""
    backup = tmp.with_name(tmp.name + "-old")
    shutil.rmtree(backup, ignore_errors=True)
    saved, moved = [], []

    def move(rel: str, source: Path, target: Path) -> None:
        (target / rel).parent.mkdir(parents=True, exist_ok=True)
        os.replace(source / rel, target / rel)

    try:
        for rel in dict.fromkeys([*(old or ()), *files]):
            p = root / rel
            if p.is_file() and p.resolve().is_relative_to(root.resolve()):
                move(rel, root, backup)
                saved.append(rel)
        for rel in dict.fromkeys(files):  # an archive may list a file twice
            move(rel, tmp, root)
            moved.append(rel)
    except OSError:
        for rel in moved:
            (root / rel).unlink(missing_ok=True)
        for rel in saved:
            move(rel, backup, root)
        raise
    finally:
        shutil.rmtree(backup, ignore_errors=True)
    for rel in saved:
        _prune_empty(root, (root / rel).parent)


def _remove_files(root: Path, files: "Sequence[str]") -> None:
    for rel in files or ():
        p = root / rel
        if p.is_file() and p.is_relative_to(root):
            p.unlink(missing_ok=True)
            _prune_empty(root, p.parent)


def _prune_empty(root: Path, d: Path) -> None:
    try:
        while d != root and list(d.iterdir()) == []:
            d.rmdir()
            d = d.parent
    except OSError:
        pass


# ----------------------------------------------------------------------
# resolution
# ----------------------------------------------------------------------


def _is_prerelease(version: str) -> bool:
    m = _VERSION.fullmatch(version.strip())
    return m is None or bool(m["pre"] or m["dev"])


def _wheel_rank(cand: tuple) -> tuple:
    """The version decides; the tags only choose between wheels of one version."""
    return cand[1], cand[0]


def _releases(info: dict, spec: "Optional[str]") -> "dict[str, list]":
    """The versions that satisfy *spec* with their files.

    A file its author has withdrawn ("yanked") only counts if *spec* asks for
    that very version, like in pip."""
    exact = re.fullmatch(r"\(?\s*={2,3}[^,*]+", (spec or "").strip()) is not None
    return {
        version: [u for u in uploads or () if exact or not u.get("yanked")]
        for version, uploads in (info.get("releases") or {}).items()
        if _satisfies(spec or "", version)
    }


def _pick_version(dist: str, info: dict, spec: str) -> "tuple[Optional[str], Optional[dict]]":
    """Choose the newest non-prerelease version with a usable wheel, and the
    most compatible wheel of that version.  Returns ``(version, file_entry)``."""
    cands = []
    for version, uploads in _releases(info, spec).items():
        for u in uploads:
            if u.get("packagetype") != "bdist_wheel" or not _python_ok(u):
                continue
            score = _compat_score(*_wheel_tags(u.get("filename", "")))
            if score is None:
                continue
            cands.append((score, _ver_parts(version), version, u))
    if not cands:
        return None, None
    finals = [c for c in cands if not _is_prerelease(c[2])]
    pool = finals or cands
    score, _vp, version, fe = max(pool, key=_wheel_rank)
    return version, fe


#: Folders of an sdist that are not part of the library, even with __init__.py.
_NOT_SHIPPED = {
    "test", "tests", "testing", "doc", "docs", "example", "examples",
    "benchmark", "benchmarks", "script", "scripts", "tool", "tools",
}


def _sdist_packages(members, dist: str, version: str) -> "tuple[str, set[str]]":
    """Folder of the sdist that holds the packages (with a final slash) and
    their names.  ``src/`` wins over the top folder."""
    found: "dict[str, set[str]]" = {}
    for name in members:
        folder, _, file = name.rpartition("/")
        base, _, package = folder.rpartition("/")
        if file not in ("__init__.py", "__init__.pyw"):
            continue
        if not base.startswith(f"{dist}-{version}") or base.partition("/")[2] not in ("", "src"):
            continue
        if package not in _NOT_SHIPPED or package == dist:
            found.setdefault(base + "/", set()).add(package)
    if not found:
        return "", set()
    base = max(found, key=lambda b: b.endswith("/src/"))
    return base, found[base]


def _unpack_sdist(
    uploads: "Sequence[dict]", root: Path, tmp: Path, dist: str, version: str
) -> "list[str]":
    """Extract the library from the source distribution (sdist) into *tmp*.

    Copies the packages found in ``{name}-{ver}/`` or ``{name}-{ver}/src/`` and
    the single modules its ``top_level.txt`` lists, but not ``setup.py``, tests
    or documentation.  Returns the list of relative paths written, empty when
    the sdist exposes no clearly importable package.  Only used when no
    compatible wheel exists.
    """
    sdist = next(
        iter([u for u in uploads if u.get("packagetype") == "sdist" and _python_ok(u)]),
        None,
    )
    if sdist is None:
        return []
    dl = root / f".dl-sdist-{dist}-{os.getpid()}.tar.gz"
    try:
        _download(sdist["url"], dl, (sdist.get("digests") or {}).get("sha256"))
        with tarfile.open(dl) as tf:
            members = {posixpath.normpath(m.name): m for m in tf.getmembers() if not m.isdir()}
            base, packages = _sdist_packages(members, dist, version)
            if not packages:
                return []
            wanted = set(packages)
            for name, member in members.items():
                if name.endswith(".egg-info/top_level.txt") and name.count("/") <= base.count("/") + 1:
                    listing = tf.extractfile(member)
                    if listing is not None:
                        tops = listing.read().decode("utf-8", "replace").split()
                        wanted.update(f"{top}.py" for top in tops)
            files = []
            for name in sorted(members):
                rel = name[len(base):]
                if not name.startswith(base) or rel.split("/")[0] not in wanted:
                    continue
                target = tmp / rel
                if not target.resolve().is_relative_to(tmp.resolve()):
                    continue
                raw = tf.extractfile(members[name])
                if raw is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(target, "wb") as out:
                    shutil.copyfileobj(raw, out)
                files.append(rel)
            return files
    finally:
        dl.unlink(missing_ok=True)


def _parse_requested(arg: str) -> "tuple[str, str]":
    """Split ``"name"`` / ``"name~=3.2"`` / ``"webview"`` into (dist, spec)."""
    arg = arg.strip()
    m = re.match(r"^([A-Za-z0-9_.\-]+)(.*)$", arg)
    if not m:
        raise LibsError(f"invalid package name {arg!r}")
    name = m.group(1)
    if "[" in name:
        name = name.split("[", 1)[0]
    return import_to_dist(name), m.group(2).strip()


def _metadata(index: str, dist: str, version: str, info: dict) -> dict:
    """The metadata of *version*.  *info* describes the newest one, whose
    dependencies may differ."""
    meta = info.get("info") if isinstance(info.get("info"), dict) else info
    if not meta.get("version") or _cmp(meta["version"], version) == 0:
        return meta
    try:
        own = _fetch_json(index, f"{dist}/{version}").get("info")
    except LibsError:  # a mirror without pages of single versions
        return meta
    return own if isinstance(own, dict) else meta


def _requires_of(info: dict) -> "list[tuple[str, str, str]]":
    """Flatten ``info.requires_dist`` into (name, spec, marker) triples."""
    out = []
    for req in info.get("requires_dist") or ():
        if not isinstance(req, str) or not req.strip():
            continue
        head = req
        marker = ""
        if ";" in head:
            head, marker = head.split(";", 1)
        m = re.match(r"^([A-Za-z0-9_.\-]+)", head.strip())
        if not m:
            continue
        name = m.group(1)
        spec = head[m.end():].replace("(", "").replace(")", "").strip()
        out.append((name, spec, (marker or "").strip()))
    return out


def fetch(
    names: "Sequence[str]",
    upgrade: bool = False,
    index: "Optional[str]" = None,
    with_deps: bool = True,
    verbose: bool = True,
    on_progress: "Optional[Callable[[str, str], None]]" = None,
) -> "list[str]":
    """Install *names* (and, by default, their dependencies) into the libs root.

    Returns the list of distributions present after the run (installed +
    already-satisfied).  Raises :class:`LibsError` when a requested package
    cannot be fetched.  The manifest is durable per completed install: a failed
    package later in the queue never rolls back the ones that already finished,
    and a failed re-install leaves the previously installed version untouched.
    Mutating runs take a lock file first, so concurrent ``pytopyx install``
    invocations do not corrupt each other.
    """
    root = libs_dir()
    root.mkdir(parents=True, exist_ok=True)
    locked = _libs_lock(root)
    try:
        _clean_stale_temp(root)
        manifest = layout()
        packages = manifest.setdefault("packages", {})
        base = index or DEFAULT_INDEX
        queue: "deque[tuple[str, str]]" = deque()
        for arg in names:
            queue.append(_parse_requested(arg))
        requested = {dist for dist, _ in queue}
        seen = set()
        while queue:
            dist, spec = queue.popleft()
            if dist in seen:
                continue
            seen.add(dist)
            known = packages.get(dist)
            if not upgrade and known and _satisfies(spec, known.get("version", "")):
                continue
            if on_progress:
                on_progress("resolve", dist)
            info = _fetch_json(base, dist)
            version, fe = _pick_version(dist, info, spec if spec else None)
            old_files = (known or {}).get("files") or []
            if version is None or fe is None:
                sdist_files: "list[str]" = []
                sdist_version: "Optional[str]" = None
                releases = _releases(info, spec)
                for cand_version in sorted(releases, key=_ver_parts, reverse=True):
                    sdist_version = cand_version
                    try:
                        with _staging(root, dist) as tmp:
                            sdist_files = _unpack_sdist(
                                releases[cand_version], root, tmp, dist, cand_version)
                            if sdist_files:
                                _replace_files(root, tmp, sdist_files, old_files)
                                break
                    except (OSError, EOFError, tarfile.TarError, zlib.error) as exc:
                        raise LibsError(f"{dist}: cannot unpack sdist: {exc}") from exc
                if sdist_files:
                    if on_progress:
                        on_progress("fetch", f"{dist} {sdist_version} (sdist)")
                    packages[dist] = {
                        "version": sdist_version,
                        "sha256": "",
                        "dist_info": "",
                        "files": sdist_files,
                        "source": "sdist",
                    }
                    _write_layout(manifest)
                    if verbose:
                        _log(f"installed {dist} {sdist_version} (sdist)", on_progress=on_progress)
                    if with_deps:
                        meta = _metadata(base, dist, sdist_version, info)
                        for name, dep_spec, marker in _requires_of(meta):
                            if not env_marker(marker):
                                continue
                            queue.append((import_to_dist(name.split("[", 1)[0]), dep_spec))
                    continue
                plat_names = " / ".join(sorted([n for n in (info.get("releases") or {})])[:6])
                msg = (
                    f"{dist}: no wheel or usable source distribution for "
                    f"{_target()['python']}-{_target()['platform']} "
                    f"(releases seen: {plat_names or 'none'})"
                )
                if with_deps and dist not in requested:
                    # A transitive dependency stuck on an unusable release is not
                    # fatal: the app's own graph will reveal a missing import at
                    # build time if it is actually reachable.
                    if verbose:
                        print(f"warning: {msg}, skipped")
                    continue
                raise LibsError(msg)
            sha = (fe.get("digests") or {}).get("sha256")
            if on_progress:
                on_progress("fetch", f"{dist} {version}")
            dl = root / f".dl-{dist}-{os.getpid()}.whl"
            try:
                _download(fe["url"], dl, sha)
                with _staging(root, dist) as tmp:
                    files, dist_info = _unpack_wheel(dl, tmp, dist, version)
                    _replace_files(root, tmp, files, old_files)
            except (OSError, EOFError, zipfile.BadZipFile, zlib.error) as exc:
                raise LibsError(f"{dist}: cannot unpack wheel: {exc}") from exc
            finally:
                dl.unlink(missing_ok=True)
            packages[dist] = {
                "version": version,
                "sha256": sha or "",
                "dist_info": dist_info,
                "files": files,
            }
            _write_layout(manifest)
            if verbose:
                tags = _wheel_tags(fe.get("filename", ""))
                _log(f"installed {dist} {version} ({'-'.join(tags)})", on_progress=on_progress)
            if with_deps:
                meta = _metadata(base, dist, version, info)
                for name, dep_spec, marker in _requires_of(meta):
                    if not env_marker(marker):
                        continue
                    queue.append((import_to_dist(name.split("[", 1)[0]), dep_spec))
        manifest["target"] = _target()
        _write_layout(manifest)
        if verbose:
            _hints(packages, names)
        return sorted(packages)
    finally:
        if locked:
            _release_lock()


# ----------------------------------------------------------------------
# helpers for list / remove / upgrade
# ----------------------------------------------------------------------


def _log(msg: str, on_progress: "Optional[Callable[[str, str], None]]" = None) -> None:
    if on_progress:
        on_progress("message", msg)
    else:
        print(msg)


def _hints(packages: dict, names: "Sequence[str]") -> None:
    wanted = {import_to_dist(n) for n, _ in [_parse_requested(x) for x in names]}
    touched = sorted({d for d in packages if d in wanted})
    for d in touched:
        hint = _RUNTIME_HINTS.get(d)
        if hint:
            print(f"hint: {hint}.")


def _remove_one(dist: str) -> bool:
    root = libs_dir()
    manifest = layout()
    packages = manifest.setdefault("packages", {})
    entry = packages.pop(dist, None)
    if entry is None:
        return False
    _remove_files(root, entry.get("files"))
    dinfo = root / entry.get("dist_info", "")
    if dinfo.is_dir():
        shutil.rmtree(dinfo, ignore_errors=True)
    _prune_empty(root, dinfo.parent)
    _write_layout(manifest)
    return True


def remove(*names: str) -> "list[str]":
    """Remove installed distributions matching *names* (import names accepted)."""
    locked = _libs_lock(libs_dir())
    try:
        removed = []
        for arg in names:
            dist, _ = _parse_requested(arg)
            if _remove_one(dist):
                removed.append(dist)
        return removed
    finally:
        if locked:
            _release_lock()


def upgrade(*names: str, index: "Optional[str]" = None) -> "list[str]":
    """Reinstall *names* at their newest compatible version (with deps)."""
    return fetch(names, upgrade=True, index=index)
