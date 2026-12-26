"""What installed packages say about themselves.

The import graph knows modules only.  The ``dist-info`` folder of a package
adds what the code does not show: which files belong together (``RECORD``) and
which other packages it cannot work without (``Requires-Dist``).
"""

from __future__ import annotations

import ast
import csv
import os
import re
import sys
from email.parser import HeaderParser
from functools import cached_property
from pathlib import Path
from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple

_EXTENSIONS = (".pyd", ".so")
_REQUIREMENT = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[([^\]]*)\])?")
_PLATFORM = {
    "sys_platform": sys.platform,
    "os_name": os.name,
    "platform_system": {"win32": "Windows", "darwin": "Darwin"}.get(
        sys.platform, "Linux"),
}


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _applies(marker: str, extras: "Iterable[str]") -> bool:
    """Does a requirement with this *marker* count on this system?

    Only the system and the extras decide.  Conditions on the Python version
    are taken as met: packages list the versions known at release time, and
    pyscreeze for one does not mention Pillow for Python 3.12.
    """
    if not marker.strip():
        return True
    try:
        tree = ast.parse(marker.strip(), mode="eval").body
    except SyntaxError:
        return True

    def value(node: ast.AST) -> bool:
        if isinstance(node, ast.BoolOp):
            results = [value(v) for v in node.values]
            return all(results) if isinstance(node.op, ast.And) else any(results)
        if not isinstance(node, ast.Compare) or len(node.ops) != 1:
            return True
        sides = (node.left, node.comparators[0])
        name = next((s.id for s in sides if isinstance(s, ast.Name)), "")
        text = next((s.value for s in sides if isinstance(s, ast.Constant)), "")
        op = node.ops[0]
        if name == "extra":
            return normalize(str(text)) in extras
        if name in _PLATFORM:
            if isinstance(op, ast.Eq):
                return _PLATFORM[name] == text
            if isinstance(op, ast.NotEq):
                return _PLATFORM[name] != text
        return True

    return value(tree)


class Package:
    """One installed distribution, read from its ``dist-info`` folder."""

    def __init__(self, info: Path) -> None:
        self.info = info
        self.site = info.parent
        name, _, self.version = info.name[: -len(".dist-info")].rpartition("-")
        self.name = normalize(name)
        self._size = 0

    @cached_property
    def files(self) -> "List[str]":
        """Installed files, relative to ``site-packages``."""
        try:
            text = (self.info / "RECORD").read_text(encoding="utf-8")
            rows = [row for row in csv.reader(text.splitlines()) if row]
        except (OSError, ValueError, csv.Error):
            return []
        self._size = sum(int(row[2]) for row in rows if len(row) > 2 and row[2].isdigit())
        return [row[0].replace("\\", "/") for row in rows]

    @property
    def size(self) -> int:
        return self._size if self.files else 0

    @cached_property
    def top_modules(self) -> "Set[str]":
        """Names the package can be imported by."""
        tops = set()
        for file in self.files:
            first, _, rest = file.partition("/")
            if rest:
                if rest.endswith((".py", *_EXTENSIONS)) and first.isidentifier():
                    tops.add(first)
            elif first.endswith((".py", *_EXTENSIONS)):
                tops.add(first.split(".")[0])
        return tops

    @cached_property
    def root_extensions(self) -> "List[str]":
        """Extension modules next to the package's folder.  Code compiled with
        mypyc or cffi loads them without an import statement."""
        return sorted(
            file.split(".")[0] for file in self.files
            if "/" not in file and file.endswith(_EXTENSIONS)
        )

    @cached_property
    def entry_points(self) -> "List[Tuple[str, str, str]]":
        """``(group, line, module)`` of ``entry_points.txt``."""
        found, group = [], ""
        try:
            text = (self.info / "entry_points.txt").read_text(encoding="utf-8")
        except (OSError, ValueError):
            return found
        for line in map(str.strip, text.splitlines()):
            if line.startswith("["):
                group = line.strip("[] ")
            elif "=" in line and line[0] not in "#;":
                target = line.partition("=")[2].partition(":")[0]
                found.append((group, line, target.split("[")[0].strip()))
        return found

    def modules_below(self, folder: Path) -> "List[str]":
        """Every module of the package in *folder* and its subfolders."""
        prefix = folder.relative_to(self.site).as_posix() + "/"
        names = set()
        for file in self.files:
            if file.startswith(prefix) and file.endswith((".py", *_EXTENSIONS)):
                parts = file.split("/")
                parts[-1] = parts[-1].split(".")[0]
                if parts[-1] == "__init__":
                    parts.pop()
                if all(p.isidentifier() for p in parts) and parts[-1] != "__main__":
                    names.add(".".join(parts))
        return sorted(names)

    @property
    def own_plugins(self) -> "List[str]":
        """Parts of the package that it finds through its own entry points,
        like the backends of keyring."""
        return sorted({
            module for group, _, module in self.entry_points
            if group.split(".")[0] in self.top_modules
        })

    def entry_points_of(self, modules: "Iterable[str]") -> str:
        """``entry_points.txt`` with only those that lead to *modules*."""
        text, last = [], ""
        for group, line, module in self.entry_points:
            if module in modules and group not in ("console_scripts", "gui_scripts"):
                if group != last:
                    text.append(f"[{group}]")
                    last = group
                text.append(line)
        return "\n".join(text)

    @cached_property
    def _all_requirements(self) -> "List[Tuple[str, FrozenSet[str], str]]":
        try:
            text = (self.info / "METADATA").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        found = []
        for line in HeaderParser().parsestr(text).get_all("Requires-Dist") or ():
            spec, _, marker = line.partition(";")
            match = _REQUIREMENT.match(spec)
            if match:
                extras = frozenset(
                    normalize(e.strip()) for e in (match[2] or "").split(",") if e.strip())
                found.append((normalize(match[1]), extras, marker))
        return found

    def requirements(self, extras: "Iterable[str]" = ()) -> "List[Tuple[str, FrozenSet[str]]]":
        """``(package, its extras)`` this package needs on this system."""
        return [
            (name, wanted) for name, wanted, marker in self._all_requirements
            if _applies(marker, extras)
        ]

    @property
    def offered_extras(self) -> "Set[str]":
        """Packages that add a feature to this one, without those for its own
        development."""
        return {
            name for name, _, marker in self._all_requirements
            if (extra := re.search(r"extra\s*==\s*['\"]([^'\"]+)", marker))
            and not re.search(r"test|dev|doc|lint|typing|build|all", extra[1], re.I)
        }


class PackageIndex:
    """The packages installed in a list of ``site-packages`` folders."""

    def __init__(self, sites: "Sequence[Path]") -> None:
        self._by_name: "Dict[str, Package]" = {}
        self._by_top: "Dict[Tuple[Path, str], List[Package]]" = {}
        self._needs: "Dict[str, Set[str]]" = {}
        self.sites = list(sites)
        for site in self.sites:
            for info in sorted(site.glob("*.dist-info")):
                package = Package(info)
                self._by_name.setdefault(package.name, package)
                for top in package.top_modules:
                    self._by_top.setdefault((site, top), []).append(package)

    def find(self, name: str) -> "Optional[Package]":
        return self._by_name.get(normalize(name))

    def providing(self, top: str) -> "Optional[Package]":
        """The package that ``import <top>`` loads."""
        for site in self.sites:
            found = self._by_top.get((site, top))
            if found:
                return found[0]
        return None

    def owner(self, path: "Optional[Path]") -> "Optional[Package]":
        """The package that installed the file *path*."""
        if path is None:
            return None
        for site in self.sites:
            try:
                rel = path.relative_to(site)
            except ValueError:
                continue
            found = self._by_top.get((site, rel.parts[0].split(".")[0]), [])
            if not found:
                continue  # Lib contains site-packages
            if len(found) == 1:
                return found[0]
            # A folder shared by several packages, such as ``google``.
            name = rel.as_posix().lower()
            for package in found:
                if any(file.lower() == name for file in package.files):
                    return package
            return found[0]
        return None

    def needs(self, package: Package) -> "Set[str]":
        """Names of all packages *package* requires, directly or not."""
        known = self._needs.get(package.name)
        if known is not None:
            return known
        seen: "Set[Tuple[str, FrozenSet[str]]]" = set()
        todo = package.requirements()
        while todo:
            item = todo.pop()
            if item in seen:
                continue
            seen.add(item)
            other = self._by_name.get(item[0])
            if other is not None:
                todo.extend(other.requirements(item[1]))
        names = self._needs[package.name] = {name for name, _ in seen}
        return names

    def required_modules(self, package: Package) -> "Set[str]":
        """Import names of the packages *package* requires directly."""
        names: "Set[str]" = set()
        for name, _ in package.requirements():
            other = self._by_name.get(name)
            if other is not None:
                names |= other.top_modules
        return names


def project_requirements(folders: "Iterable[Path]") -> "Set[str]":
    """Packages listed in the project's ``requirements.txt`` or
    ``pyproject.toml``."""
    names: "Set[str]" = set()
    for folder in folders:
        lines: "List[str]" = []
        try:
            lines += (folder / "requirements.txt").read_text(
                encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            pass
        try:
            import tomllib

            with (folder / "pyproject.toml").open("rb") as file:
                listed = tomllib.load(file).get("project", {}).get("dependencies", [])
            lines += [line for line in listed if isinstance(line, str)]
        except (ImportError, OSError, ValueError, AttributeError, TypeError):
            pass
        for line in lines:
            match = _REQUIREMENT.match(line)
            if match:
                names.add(normalize(match[1]))
    return names


def installed_signature(dirs: "Iterable[Path]") -> str:
    """Changes whenever a package is installed, updated or removed."""
    found = []
    for folder in dirs:
        try:
            found += [name for name in os.listdir(folder) if name.endswith(".dist-info")]
        except OSError:
            pass
        found.append("|")
    return "\0".join(found)
