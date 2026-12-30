"""Build PytoPyx with itself: ``dist\\pytopyx`` with ``pytopyx.exe`` (command
line) and ``pytopyx-gui.exe`` (window), which share everything else.

Two programs, because Windows opens a console for one kind of exe and does not
let a terminal wait for the other.

With ``PYTOPYX_SIGN`` set both are signed.  It holds the certificate as options
of signtool: ``/sha1 THUMBPRINT``.  Other programs can see them, so no passwords.
"""

import os
import shlex
import shutil
import sys
import tempfile
import time
from importlib import metadata
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

from pytopyx.compilers import (  # noqa: E402
    NO_COMPILER_MESSAGE,
    build_embed,
    find_compiler,
)
from pytopyx.compilers.discovery import PythonEnv  # noqa: E402
from pytopyx.compilers.embed.cache import write_code_hashes  # noqa: E402
from pytopyx.compilers.embed.inno import _stage_inno  # noqa: E402
from pytopyx.compilers.embed.pack import _sha256_file  # noqa: E402
from pytopyx.compilers.embed.runtime import ship_tcl  # noqa: E402
from pytopyx.proc import run_tool  # noqa: E402

_HERE = _REPO / "exe"
_TOOLING = _REPO / "tooling"
_OUT = _REPO / "dist" / "pytopyx"

# Shipped packages, each with its license in ``_stage_docs``.
_PACKAGES = {"cython", "pygments", "pefile"}

# Stdlib parts no user project needs.
_LIB_SKIP = {"site-packages", "test", "idlelib", "turtledemo", "ensurepip"}


def _copy(src: Path, dst: Path) -> None:
    """Antivirus software briefly locks freshly written DLLs."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(6):
        try:
            shutil.copy2(src, dst)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.7 * (attempt + 1))


def _build_programs(out: Path) -> None:
    hashes = _HERE / "_pytopyx_dll_hashes.py"
    hashes.write_text(
        f"_VPK_DLL_SHA256 = {_sha256_file(_TOOLING / 'vpk.dll')!r}\n",
        encoding="utf-8")
    write_code_hashes(_REPO / "src" / "pytopyx" / "_code_hashes.py")

    def build(entry: Path, name: str, folder: Path, windowed: bool) -> None:
        build_embed(
            sources=[entry, _HERE / "_deps.py", hashes],
            out_dir=folder,
            exe_name=name,
            windowed=windowed,
            standalone=False,  # has its own Lib and uses the user's packages
            skip_libs=["numpy"],  # the translator only knows its name
            project_roots=[_REPO / "src", _REPO / "gui", _HERE],
        )

    build(_REPO / "gui" / "entry.py", "pytopyx-gui", out, True)
    # A build clears its folder, so the second one gets its own.
    with tempfile.TemporaryDirectory(prefix="pytopyx-cli-") as tmp:
        build(_HERE / "entry.py", "pytopyx", Path(tmp), False)
        shutil.copytree(tmp, out, dirs_exist_ok=True)
    shipped = {f.name.partition("-")[0] for f in (out / "_libs").glob("*.dist-info")}
    if shipped != _PACKAGES:
        raise SystemExit(f"error: expected the packages {sorted(_PACKAGES)}, "
                         f"found {sorted(shipped)}")


def _stage_python(out: Path) -> None:
    """What programs are built from: headers, import library, the standard
    library and Tcl."""
    base = Path(sys.base_prefix)
    pyver = f"python{sys.version_info.major}{sys.version_info.minor}"

    def ignore(folder, names):
        skip = _LIB_SKIP if Path(folder) == base / "Lib" else ()
        return [n for n in names if n in skip or n == "__pycache__"]

    for name in ("include", "Lib", "DLLs"):
        shutil.copytree(base / name, out / name, ignore=ignore)
    _copy(base / "libs" / f"{pyver}.lib", out / "libs" / f"{pyver}.lib")
    if not ship_tcl(out, PythonEnv.detect()):
        raise SystemExit("error: no tcl folder in base Python")


def _stage_tools(out: Path) -> None:
    for name in ("vpk.dll", "unvpk.dll", "assetsrv.dll"):
        _copy(_TOOLING / name, out / "tooling" / name)
    for name in ("appkit.pyd", "WebView2Loader.dll"):
        _copy(_TOOLING / name, out / "_libs" / name)
    _stage_inno(out)


def _stage_docs(out: Path) -> None:
    for name in ("LICENSE", "README.md", "README_ru.md"):
        _copy(_REPO / name, out / name)
    for doc in sorted((_REPO / "docs").glob("*.md")):
        if doc.name != "pypi.md":
            _copy(doc, out / "docs" / doc.name)
    licenses = out / "licenses"
    _copy(Path(sys.base_prefix) / "LICENSE.txt", licenses / "Python.txt")
    _copy(_TOOLING / "inno" / "license.txt", licenses / "Inno Setup.txt")
    # The Cython wheel carries no license text, so the repo keeps a copy.
    _copy(_HERE / "licenses" / "Cython.txt", licenses / "Cython.txt")
    for dist in ("Pygments", "pefile"):
        found = [f for f in metadata.files(dist) or ()
                 if f.name.upper().startswith(("LICENSE", "COPYING"))]
        if not found:
            raise SystemExit(f"error: no license file for {dist}")
        _copy(Path(found[0].locate()), licenses / f"{dist}.txt")


def _find_signtool() -> str:
    found = shutil.which("signtool")
    if found:
        return found
    kits = Path(os.environ.get("ProgramFiles(x86)", "")) / "Windows Kits" / "10" / "bin"
    tools = sorted(
        kits.glob("10.*/x64/signtool.exe"),
        key=lambda p: [int(n) for n in p.parts[-3].split(".")])
    if not tools:
        raise SystemExit("error: signtool.exe not found, install the Windows SDK")
    return str(tools[-1])


def _sign(programs: "list[Path]", certificate: str) -> None:
    """Sign with a time stamp, so that the signature outlives the certificate."""
    options = [o.strip('"') for o in shlex.split(certificate, posix=False)]
    result = run_tool([
        _find_signtool(), "sign", *options, "/fd", "sha256",
        "/tr", "http://timestamp.digicert.com", "/td", "sha256",
        "/d", "PytoPyx", *map(str, programs)])
    if result.returncode != 0:
        raise SystemExit(f"error: signing failed\n{result.stdout}{result.stderr}")


def main() -> int:
    if find_compiler() is None:
        print(f"error: {NO_COMPILER_MESSAGE}", file=sys.stderr)
        return 2
    started = time.time()
    if _OUT.exists():
        try:
            # A running program cannot be deleted.
            for exe in _OUT.glob("*.exe"):
                exe.unlink()
        except PermissionError:
            print(f"error: {_OUT} is in use, close PytoPyx", file=sys.stderr)
            return 2
        shutil.rmtree(_OUT)
    _build_programs(_OUT)
    _stage_python(_OUT)
    _stage_tools(_OUT)
    _stage_docs(_OUT)
    if os.environ.get("PYTOPYX_SIGN"):
        _sign(sorted(_OUT.glob("*.exe")), os.environ["PYTOPYX_SIGN"])
    print(f"built {_OUT} in {time.time() - started:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
