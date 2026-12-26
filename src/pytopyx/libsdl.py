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
import io
import json
import os
import platform
import posixpath
import re
import shutil
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
from collections import deque
from pathlib import Path
from typing import Callable, Optional, Sequence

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


def _ver_parts(v: str) -> tuple:
    out = []
    for t in re.split(r"[.\-+]", re.sub(r"^[vV]", "", v or "")):
        if not t:
            out.append(("e",))
        elif t.isdigit():
            out.append(("n", int(t)))
        else:
            m = re.match(r"(\d*)([a-zA-Z]+)(\d*)", t)
            if m:
                out.append(("s", m.group(1) or "", m.group(2).lower(), m.group(3) or ""))
            else:
                out.append(("s", "", t.lower(), ""))
    return tuple(out)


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
        m = re.search(r"([<>]=?|==|!=|~=)\s*([0-9][^,;]*)", part)
        if not m:
            continue
        op, wanted = m.group(1), m.group(2).strip()
        if op == "~=":
            toks = wanted.split(".")
            if _cmp(wanted, ver) > 0:
                return False
            if len(toks) >= 2:
                upper = f"{toks[0]}.{int(toks[1]) + 1}"
            else:
                upper = str(int(toks[0]) + 1)
            if _cmp(upper, ver) <= 0:
                return False
        elif op == "==":
            if wanted.endswith(".*"):
                if not ver.startswith(wanted[:-2]):
                    return False
            elif _cmp(wanted, ver) != 0:
                return False
        elif op == "!=":
            if wanted.endswith(".*"):
                if ver.startswith(wanted[:-2]):
                    return False
            elif _cmp(wanted, ver) == 0:
                return False
        elif op == ">=" and _cmp(ver, wanted) < 0:
            return False
        elif op == "<=" and _cmp(ver, wanted) > 0:
            return False
        elif op == ">" and _cmp(ver, wanted) <= 0:
            return False
        elif op == "<" and _cmp(ver, wanted) >= 0:
            return False
    return True


# ---- environment markers -------------------------------------------------


_MARKER_OPS = ("==", "!=", ">=", "<=", ">", "<", "~=")
_VERSION_LIKE = {"python_version", "python_full_version"}


def _marker_value(name: str) -> str:
    n = name.strip().strip("'\"").lower()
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
    if n == "implementation_name":
        return sys.implementation.name
    if n == "platform_python_implementation":
        return platform.python_implementation()
    return ""


def _split_top(expr: str, sep: str) -> "list[str]":
    depth = 0
    start = 0
    out = []
    for i, ch in enumerate(expr):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and expr[i : i + len(sep)] == sep:
            out.append(expr[start:i].strip())
            start = i + len(sep)
    out.append(expr[start:].strip())
    return out


def _marker_atom(a: str) -> bool:
    a = a.strip()
    if not a:
        return True
    for op in _MARKER_OPS:
        if op in a:
            left, right = a.split(op, 1)
            return _marker_cmp(left.strip(), op, right.strip().strip("'\""))
    m = re.match(r"^(.+?)\s+(not in|in)\s+(.+)$", a)
    if m:
        lname, op, rlist = m.group(1), m.group(2), m.group(3).strip().strip("'\"").split(",")
        lv = _marker_value(lname)
        return lv not in [x.strip() for x in rlist] if op == "not in" else lv in [x.strip() for x in rlist]
    return True


def _marker_cmp(left: str, op: str, right: str) -> bool:
    lv = _marker_value(left)
    if left.strip().strip("'\"").lower() in _VERSION_LIKE:
        c = _cmp(lv, right)
    else:
        c = (lv > right) - (lv < right)
    if op == "==":
        return lv == right
    if op == "!=":
        return lv != right
    if op == ">=":
        return c >= 0
    if op == "<=":
        return c <= 0
    if op == ">":
        return c > 0
    if op == "<":
        return c < 0
    if op == "~=":
        return _satisfies(f"~={right}", lv)
    return True


def env_marker(marker: str) -> bool:
    """True when a dependency marked *marker* applies to this environment.

    Unknown variables/defaults resolve to True (be permissive); ``extra``
    markers never apply (we never install extras).
    """
    marker = (marker or "").strip()
    if not marker:
        return True
    return all(
        [any([_marker_atom(a) for a in _split_top(o, " or ")]) for o in _split_top(marker, " and ")]
    )


# ----------------------------------------------------------------------
# network
# ----------------------------------------------------------------------


def _http_json(url: str) -> "tuple[dict, bytes]":
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        raise LibsError(f"server error {exc.code} for {url}") from exc
    except urllib.error.URLError as exc:
        raise LibsError(f"cannot reach {url}: {exc.reason}") from exc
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
    if expected_sha and h.hexdigest() != expected_sha:
        raise LibsError(f"checksum mismatch for {url}")


# ----------------------------------------------------------------------
# wheel unpack
# ----------------------------------------------------------------------


def _unpack_wheel(wheel_path: Path, root: Path, dist: str, version: str) -> tuple:
    """Extract *wheel_path* into *root* (flat site-packages layout).

    Returns ``(files, dist_info)`` where *files* are the relative paths written
    and *dist_info* is the ``<dist>-<version>.dist-info`` directory name.
    """
    tmp = root / f".tmp-{dist}-{os.getpid()}"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    dist_info = ""
    files = []
    try:
        with zipfile.ZipFile(wheel_path) as zf:
            names = zf.namelist()
            dist_info = next(
                iter([n for n in names if re.match(r"^[^/]+\.dist-info/$", n)]),
                f"{dist}-{version}.dist-info/",
            ).rstrip("/")
            for item in names:
                zi = zf.getinfo(item)
                n = posixpath.normpath(item.replace("\\", "/"))
                if not n or n.startswith("..") or posixpath.isabs(n) or n.endswith("/"):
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
        for f in files:
            src = tmp / f
            dst = root / f
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return files, dist_info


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
    return any([re.search(r"[a-zA-Z]", p) for p in re.split(r"[.\-]", version) if p])


def _wheel_rank(cand: tuple) -> tuple:
    return cand[0], cand[1]


def _pick_version(dist: str, info: dict, spec: str) -> "tuple[Optional[str], Optional[dict]]":
    """Choose the newest non-prerelease version with a usable wheel, favouring
    the most compatible tag set.  Returns ``(version, file_entry)``."""
    cands = []
    for version, uploads in info.get("releases", {}).items():
        if not _satisfies(spec, version):
            continue
        for u in uploads or ():
            if u.get("packagetype") != "bdist_wheel":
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


def _install_sdist(info: dict, root: Path, dist: str, version: str) -> "list[str]":
    """Try to install *dist* from its source distribution (sdist).

    Finds the Python package directory inside the tarball (``{name}-{ver}/<pkg>``
    or ``.../src/<pkg>``), extracts its files into *root* and returns the list
    of installed relative paths.  Empty list when the sdist exposes no clearly
    importable package.  Only used when no compatible wheel exists.
    """
    releases = info.get("releases") or {}
    uploads = releases.get(version) or []
    sdist = next(
        iter([u for u in uploads if u.get("packagetype") == "sdist"]),
        None,
    )
    if sdist is None:
        return []
    dl = root / f".dl-sdist-{dist}-{os.getpid()}.tar.gz"
    try:
        _download(sdist["url"], dl, (sdist.get("digests") or {}).get("sha256"))
        with tarfile.open(dl) as tf:
            members = [m.name for m in tf.getmembers() if not m.isdir()]
        # locate ``<pkg>/__init__.py`` under ``{root}/{pkg}`` or ``{root}/src/{pkg}``
        pkg_dirs: "set[str]" = set()
        normalized = {posixpath.normpath(m) for m in members}
        for name in normalized:
            parts = name.split("/")
            if parts[-1] not in ("__init__.py", "__init__.pyw"):
                continue
            if len(parts) < 3:
                continue
            candidate = (parts[0] + "/" if len(parts) == 3 else "")
            if len(parts) == 3 and parts[0].startswith(f"{dist}-{version}"):
                pkg_dirs.add((parts[0], parts[1]))
            elif len(parts) == 4 and parts[0].startswith(f"{dist}-{version}") and parts[1] == "src":
                pkg_dirs.add((parts[0], parts[2]))
        if not pkg_dirs:
            return []
        root_name, _ = sorted(pkg_dirs)[0]
        root_len = len(root_name) + 1
        files = []
        for name in sorted(normalized):
            if not name.startswith(f"{root_name}/"):
                continue
            rel = name[root_len:]  # e.g. "pkg/__init__.py" or "src/pkg/__init__.py"
            if rel.startswith("src/"):
                rel = rel[len("src/"):]
            if not rel or rel.endswith("/"):
                continue
            target = root / rel
            if not str(target.resolve()).startswith(str(root.resolve())):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with tarfile.open(dl) as tf:
                raw = tf.extractfile(name)
                if raw is None:
                    continue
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
            if version is None or fe is None:
                sdist_files: "list[str]" = []
                sdist_version: "Optional[str]" = None
                for cand_version in sorted(
                    [v for v in info.get("releases", {}) if _satisfies(spec, v)],
                    key=_ver_parts,
                    reverse=True,
                ):
                    sdist_version = cand_version
                    sdist_files = _install_sdist(info, root, dist, cand_version)
                    if sdist_files:
                        break
                if sdist_files:
                    if on_progress:
                        on_progress("fetch", f"{dist} {sdist_version} (sdist)")
                    old = packages.pop(dist, None)
                    if old:
                        _remove_files(root, old.get("files"))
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
                        meta = info.get("info") if isinstance(info.get("info"), dict) else info
                        for name, dep_spec, marker in _requires_of(meta):
                            if not env_marker(marker) or "extra" in marker:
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
                old = packages.pop(dist, None)
                if old:
                    _remove_files(root, old.get("files"))
                files, dist_info = _unpack_wheel(dl, root, dist, version)
            except (OSError, zipfile.BadZipFile) as exc:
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
                meta = info.get("info") if isinstance(info.get("info"), dict) else info
                for name, dep_spec, marker in _requires_of(meta):
                    if not env_marker(marker):
                        continue
                    # extras never installed
                    if "extra" in marker:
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


def fetch_missing_imports(
    imports: "Sequence[str]",
    index: "Optional[str]" = None,
    verbose: bool = False,
) -> "list[str]":
    """Install every distribution backing the top-level *imports* (deps kept)."""
    dists = [import_to_dist(n) for n in imports]
    return fetch(dists, index=index, verbose=verbose)