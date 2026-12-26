"""Find the file of a module in the library folders.

The same folders are asked about hundreds of modules in one build, so listings
and ``stat`` answers are remembered.
"""

from __future__ import annotations

import os
import re
import sys
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Set

_EXT_SUFFIXES = (".pyd",) if sys.platform == "win32" else (".so", ".dylib")


_PYTHON_DLL = re.compile(rb"python(3\d+t?)\.dll", re.I)


def _fits_this_python(path: Path) -> bool:
    """Can the running Python load the extension *path*?  The version is in the
    file name (``.cp313-win_amd64.pyd``) or only in the DLL it is linked to."""
    if path.name[len(path.name.split(".")[0]):] not in EXTENSION_SUFFIXES:
        return False
    if path.suffix != ".pyd":
        return True
    try:
        linked = {v.lower() for v in _PYTHON_DLL.findall(path.read_bytes())}
    except OSError:
        return False
    return not linked or b"%d%d" % sys.version_info[:2] in linked


class ModuleFiles:
    def __init__(self, dirs: "Sequence[Path]" = ()) -> None:
        self.dirs: List[Path] = list(dirs)
        self._listdirs: Dict[Path, List[str]] = {}
        self._listing_set: Dict[Path, Set[str]] = {}
        self._dir_stems: Dict[Path, Dict[str, List[str]]] = {}
        self._stats: "Dict[tuple[str, Path], bool]" = {}
        self._fits: Dict[Path, bool] = {}
        #: extension modules found only for another Python: name -> file
        self.other_python: Dict[str, Path] = {}

    def created(self, path: Path) -> None:
        """The build itself wrote the file *path*."""
        self._stats["file", path] = True

    def _listdir(self, d: Path) -> List[str]:
        try:
            return self._listdirs[d]
        except KeyError:
            pass
        entries = os.listdir(d)
        self._listdirs[d] = entries
        return entries

    def is_file(self, path: Path) -> bool:
        key = ("file", path)
        if key not in self._stats:
            self._stats[key] = path.is_file()
        return self._stats[key]

    def is_dir(self, path: Path) -> bool:
        key = ("dir", path)
        if key not in self._stats:
            self._stats[key] = path.is_dir()
        return self._stats[key]

    def _ls_set(self, d: Path) -> Set[str]:
        """Set form of the memoized listing for O(1) exact-name lookup."""
        try:
            return self._listing_set[d]
        except KeyError:
            pass
        s = set(self._listdir(d))
        self._listing_set[d] = s
        return s

    def _stems(self, d: Path) -> "Dict[str, List[str]]":
        """Per-directory index: module-name stem -> matching listing entries.

        ``extension`` matches tagged extension names such as
        ``color.cp312-win_amd64.pyd`` by the stem that precedes the first dot.
        Building this index once per directory turns the per-query full-listing
        scan (hundreds of entries times hundreds of module names) into a
        constant-time lookup against the handful of entries that share the
        queried stem."""
        try:
            return self._dir_stems[d]
        except KeyError:
            pass
        idx: "Dict[str, List[str]]" = {}
        for e in self._listdir(d):
            idx.setdefault(e.split(".", 1)[0], []).append(e)
        self._dir_stems[d] = idx
        return idx

    def extension(self, name: str) -> Optional[Path]:
        for path in self._extensions(name):
            if path not in self._fits:
                self._fits[path] = _fits_this_python(path)
            if self._fits[path]:
                self.other_python.pop(name, None)
                return path
            self.other_python.setdefault(name, path)
        return None

    def _extensions(self, name: str) -> Iterator[Path]:
        # Match against *actual* directory listings (== on-disk case), never
        # via ``Path.glob`` / ``is_file`` which are case-insensitive on
        # Windows: ``pygame.Color`` (a class attribute) would otherwise
        # resolve to the ``color.cp312-win_amd64.pyd`` sibling of the real
        # ``pygame.color`` module, shipping a duplicate extension under the
        # wrong name.
        parts = name.split(".")
        leaf = parts[-1]
        rel_dir = "/".join(parts[:-1])
        for base in self.dirs:
            d = base / rel_dir if rel_dir else base
            try:
                self._listdir(d)
            except OSError:
                continue
            entry_set = self._ls_set(d)
            stem_idx = self._stems(d)
            for suf in _EXT_SUFFIXES:
                if (leaf + suf) in entry_set:
                    yield d / (leaf + suf)
                for e in stem_idx.get(leaf, ()):
                    if e.endswith(suf) and e != leaf + suf:
                        yield d / e
                # extension package root, e.g. numpy/__init__.pyd (or
                # numpy/__init__.cp312-win_amd64.pyd).
                pkg = base / (name.replace(".", "/"))
                if self.is_dir(pkg):
                    try:
                        self._listdir(pkg)
                    except OSError:
                        continue
                    pkg_set = self._ls_set(pkg)
                    pkg_stem_idx = self._stems(pkg)
                    for psuf in _EXT_SUFFIXES:
                        if ("__init__" + psuf) in pkg_set:
                            yield pkg / ("__init__" + psuf)
                        for e in pkg_stem_idx.get("__init__", ()):
                            if e.endswith(psuf) and e != "__init__" + psuf:
                                yield pkg / e

    def source(self, name: str) -> Optional[Path]:
        for base in self.dirs:
            p = base / (name.replace(".", "/") + ".py")
            # Windows ignores case here, ``import`` does not.
            if self.is_file(p) and p.name in self._ls_set(p.parent):
                return p
        return None

    def package(self, name: str) -> Optional[Path]:
        for base in self.dirs:
            pkg = base / name.replace(".", "/")
            if self.is_file(pkg / "__init__.py") and pkg.name in self._ls_set(pkg.parent):
                return pkg
        return None
