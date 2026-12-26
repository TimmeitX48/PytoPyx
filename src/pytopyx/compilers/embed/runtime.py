"""Make an embedded app independent of any installed Python.

The layout is that of the official "embeddable" CPython package::

    app.exe
    python312.dll, vcruntime140.dll, vcruntime140_1.dll
    python312._pth      fixes sys.path and sys.prefix to this directory
    python312.zip       the standard library as bytecode
    _libs/              collected third-party packages and C extensions

Without the ``._pth`` file CPython looks for its library in the registry, i.e.
in whatever Python happens to be installed on the user's machine, and takes
the working directory for ``sys.prefix``.
"""

from __future__ import annotations

import importlib._bootstrap_external as _bootstrap_external
import importlib.metadata
import os
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Collection, List, Tuple

from ..discovery import PythonEnv
from ..toolkit import _ccache_get, _ccache_key, _ccache_put

_VC_RUNTIME = ("vcruntime140.dll", "vcruntime140_1.dll")

# Parts of Lib/ that are of no use to a finished application.
_SKIPPED_STDLIB = frozenset(
    {"site-packages", "test", "tests", "idlelib", "turtledemo", "ensurepip",
     "lib2to3", "__pycache__"}
)


def _write_stdlib_zip(lib: Path, dest: Path, unused: "Collection[str]" = ()) -> None:
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as archive:
        for folder, dirs, files in os.walk(lib):
            dirs[:] = sorted(d for d in dirs if d not in _SKIPPED_STDLIB)
            top = Path(folder) == lib
            if top:
                dirs[:] = [d for d in dirs if d not in unused]
            for name in sorted(files):
                if not name.endswith(".py") or top and name[:-3] in unused:
                    continue
                src = Path(folder, name)
                rel = src.relative_to(lib).as_posix()
                try:
                    code = compile(src.read_bytes(), rel, "exec", dont_inherit=True)
                except (SyntaxError, ValueError):
                    continue
                # A fixed timestamp keeps the archive reproducible.
                info = zipfile.ZipInfo(rel + "c", (1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                data = _bootstrap_external._code_to_timestamp_pyc(code)
                archive.writestr(info, bytes(data))


def ship_python_runtime(
    out_dir: Path, py: PythonEnv, stdlib: Path, cache: bool = True,
    unused: "Collection[str]" = (),
) -> List[str]:
    """Write everything CPython needs to start; returns the created names.

    *stdlib* is the ``Lib`` directory with the library's sources, *unused*
    names top-level modules to leave out."""
    archive = out_dir / f"{py.pyname}.zip"
    key = _ccache_key("stdlib-zip", sys.version, str(stdlib), *sorted(unused))
    cached = _ccache_get("stdlib", key) if cache else None
    if cached is not None:
        shutil.copy2(cached, archive)
    else:
        _write_stdlib_zip(stdlib, archive, unused)
        if cache:
            _ccache_put("stdlib", key, archive)
    pth = out_dir / f"{py.pyname}._pth"
    pth.write_text(f"{archive.name}\n_libs\n.\nimport site\n", encoding="utf-8")
    return [archive.name, pth.name]


def without_stdlib(
    archive: Path, stdlib: Path, plan: "List[Tuple[Path, Path]]",
    data_dirs: "List[Path]",
) -> "Tuple[List[Tuple[Path, Path]], List[Path]]":
    """Drop from the ``_libs`` *plan* and *data_dirs* what *archive*, which
    comes first in ``sys.path``, already provides."""
    with zipfile.ZipFile(archive) as z:
        names = set(z.namelist())

    def archived(src: Path) -> bool:
        return (src.is_relative_to(stdlib)
                and src.relative_to(stdlib).as_posix() + "c" in names)

    return ([item for item in plan if not archived(item[1])],
            [d for d in data_dirs if not archived(d / "__init__.py")])


def ship_vc_runtime(out_dir: Path, py: PythonEnv) -> List[str]:
    """python312.dll needs these; Windows itself does not include them."""
    folders = [py.base, Path(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32")]
    if py.dll is not None:
        folders.insert(0, py.dll.parent)
    created = []
    for name in _VC_RUNTIME:
        src = next((d / name for d in folders if (d / name).is_file()), None)
        if src is not None:
            if src.resolve() != (out_dir / name).resolve():
                shutil.copy2(src, out_dir / name)
            created.append(name)
    return created


def ship_tcl(out_dir: Path, py: PythonEnv) -> bool:
    """tkinter looks for its Tcl scripts in ``<sys.prefix>/tcl``."""
    folders = [py.base]
    if py.dll is not None:
        folders.insert(0, py.dll.parent)
    tcl = next((d / "tcl" for d in folders if (d / "tcl").is_dir()), None)
    if tcl is None:
        return False
    shipped = False
    for src in sorted(tcl.glob("t*[0-9].[0-9]*")):
        if (src / "init.tcl").is_file() or (src / "tk.tcl").is_file():
            shutil.copytree(
                src, out_dir / "tcl" / src.name, dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("demos"),
            )
            shipped = True
    return shipped


def external_dlls(
    package_dirs: "List[Path]",
) -> "Tuple[List[Tuple[Path, Path]], List[Tuple[Path, Path]]]":
    """DLLs that wheels install outside ``site-packages``.

    ``kivy_deps.sdl2`` for instance puts them in ``<prefix>/share/sdl2/bin``.
    Only distributions that own files in one of *package_dirs* count.  Their
    modules are returned as well, as the package usually finds them by listing
    a directory, not by an ``import`` that could be followed.

    Returns ``(dlls, modules)``, both as ``(relative destination, source)``.
    """
    dlls: "List[Tuple[Path, Path]]" = []
    modules: "List[Tuple[Path, Path]]" = []
    wanted: "dict[Path, set[str]]" = {}
    for d in package_dirs:
        wanted.setdefault(d.parent, set()).add(d.name)
    for site, names in wanted.items():
        if site.name != "site-packages":
            continue
        for dist in importlib.metadata.distributions(path=[str(site)]):
            # ``dist.files`` looks up every file on disk, which takes seconds.
            record = dist.read_text("RECORD")
            if record is not None and "../../share/" not in record.replace("\\", "/"):
                continue
            files = dist.files or []
            outside = [
                f for f in files
                if f.parts[:3] == ("..", "..", "share") and f.suffix.lower() == ".dll"
            ]
            if not outside or not any(f.parts[0] in names for f in files):
                continue
            for f in outside:
                src = site.joinpath(*f.parts).resolve()
                if src.is_file():
                    dlls.append((Path(*f.parts[2:]), src))
            for f in files:
                src = site.joinpath(*f.parts)
                if f.parts[0] in names and f.suffix == ".py" and src.is_file():
                    modules.append((Path(*f.parts), src))
    return dlls, modules
