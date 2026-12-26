"""Which parts of the standard library a program can do without.

The import graph is generous: ``json`` leads through ``re``, ``functools``,
``typing`` and ``inspect`` to ``hashlib`` and so to OpenSSL.  Nothing on that
way runs in a program that only reads JSON.  The imports listed here exist for
self-tests, command-line use of a module or a rarely called helper; a file that
only they lead to is not shipped.

Anything that could import modules in a way the graph does not see keeps the
library complete.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING, FrozenSet, Iterator, Optional, Set, Tuple

if TYPE_CHECKING:
    from .depgraph import Graph, ModuleNode

#: (importer, imported) inside the library.
_IGNORED = frozenset({
    ("importlib._bootstrap_external", "importlib.metadata"),
    ("argparse", "shutil"),  # width of the terminal
    ("tempfile", "shutil"),  # rmtree
    ("zipfile", "shutil"),  # copyfileobj
    ("importlib._bootstrap_external", "importlib.readers"),
    ("zipimport", "importlib.readers"),
    ("pathlib", "shutil"),  # rmtree
    ("pathlib", "urllib.parse"),  # as_uri(), see _NAMES
    ("pathlib", "urllib.request"),
    ("pathlib._local", "urllib.parse"),
    ("pathlib._local", "urllib.request"),
    ("random", "hashlib"),  # only without the built-in sha512
    ("random", "statistics"),  # self-test
    ("subprocess", "select"),  # POSIX
    ("subprocess", "selectors"),
    ("re._parser", "unicodedata"),  # \N{...}, see _TEXT
    ("sre_parse", "unicodedata"),
    ("traceback", "unicodedata"),  # width of source text, see _PARSERS
    ("types", "_socket"),  # CapsuleType
})
#: imported by library modules when they are run as a program.
_COMMAND_LINE = "argparse"

#: development tools, left out of the zip if nothing imports them.
_TOOLS = frozenset(
    "pydoc pydoc_data doctest unittest pdb turtle tkinter distutils venv "
    "zipapp _pyrepl".split()
)

#: needed at run time without an import statement.
_IMPLIED = {
    "socket": ("unicodedata",), "_socket": ("unicodedata",),
    "importlib.resources": ("importlib.readers",),
    "dbm": ("urllib.request",),  # dbm.sqlite3 calls as_uri()
}
#: name used by the program -> module it makes Python load.
_NAMES = {
    "as_uri": "urllib.request", "from_uri": "urllib.request",
    "CapsuleType": "_socket",
}
#: modules with which the program parses Python code of its own.
_PARSERS = frozenset({"ast", "symtable", "tokenize"})
#: text in a string constant -> module it makes Python load.
_TEXT = {
    "idna": "unicodedata", "namereplace": "unicodedata", "\\N{": "unicodedata",
    "bz2": "_bz2", "xz": "_lzma", "lzma": "_lzma",
}
#: names that can import or compile anything.
_DYNAMIC = frozenset(
    "import_module __import__ find_spec exec eval compile breakpoint help "
    "dictConfig fileConfig".split()
)
#: modules that do so on behalf of the program.
_DYNAMIC_MODULES = frozenset(
    "code codeop runpy pkgutil pickle shelve mock timeit profile cProfile "
    "trace".split()
)
#: attributes with such a name are methods of other things.
_ONLY_AS_NAME = frozenset({"compile", "eval", "exec", "help"})


def _is_main_guard(node: ast.AST) -> bool:
    return isinstance(node, ast.If) and any(
        isinstance(n, ast.Name) and n.id == "__name__" for n in ast.walk(node.test))


def _imports(tree: ast.AST, when: str = "import") -> Iterator[Tuple[str, str]]:
    """``(module, when)`` for the absolute imports of a library module.  *when*
    is ``import``, ``call`` (inside a function) or ``main``."""
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield a.name, when
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            yield node.module, when
        elif when != "main" and _is_main_guard(node):
            yield from _imports(node, "main")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            yield from _imports(node, "call" if when == "import" else when)
        else:
            yield from _imports(node, when)


def _needed(node: "ModuleNode") -> Set[str]:
    """The imports of a library module that matter to a finished program."""
    found = node.strict_imports | node.tolerant_imports
    if node.tree is None:
        return found
    when: "dict[str, Set[str]]" = {}
    for module, w in _imports(node.tree):
        when.setdefault(module, set()).add(w)

    def matters(name: str) -> bool:
        # ``from a import b`` is recorded as ``a`` and as ``a.b``.
        module = name if name in when else name.rpartition(".")[0]
        top = module.split(".")[0]
        times = when.get(module, {"import"})
        if (node.name, module) in _IGNORED or times == {"main"}:
            return False
        if "import" in times or top == node.name.split(".")[0]:
            return True
        return top != _COMMAND_LINE and top not in _TOOLS

    return {name for name in found if matters(name)}


def _is_dynamic(tree: ast.AST) -> bool:
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and n.id in _DYNAMIC:
            return True
        if isinstance(n, ast.Attribute) and n.attr in _DYNAMIC - _ONLY_AS_NAME:
            return True
        if isinstance(n, ast.alias):
            if (_DYNAMIC | _DYNAMIC_MODULES) & set(n.name.split(".")):
                return True
        if isinstance(n, ast.ImportFrom) and n.module:
            if n.module == "types" and any(a.name == "*" for a in n.names):
                return True
            if _DYNAMIC_MODULES & set(n.module.split(".")):
                return True
    return False


def unused_stdlib(
    graph: "Graph", stdlib: Optional[Path]
) -> "Tuple[FrozenSet[str], FrozenSet[str]]":
    """``(C extensions, top-level modules)`` of the library to leave out."""
    nothing: "Tuple[FrozenSet[str], FrozenSet[str]]" = (frozenset(), frozenset())
    if stdlib is None:
        return nothing

    def in_stdlib(node: "ModuleNode") -> bool:
        if node.kind == "local":
            return False
        if node.path is None:
            return True
        if node.path.parent == stdlib.parent / "DLLs":
            return True
        return node.path.is_relative_to(stdlib) and (
            "site-packages" not in node.path.relative_to(stdlib).parts)

    def on_disk(module: str) -> bool:
        return (stdlib / module).is_dir() or (stdlib / f"{module}.py").is_file()

    nodes = graph.nodes
    todo: "list[str]" = []
    for node in nodes.values():
        if in_stdlib(node):
            continue
        if node.tree is None:
            if node.path is not None:
                return nothing  # what a binary imports is unknown
            continue
        if _is_dynamic(node.tree):
            return nothing
        todo.append(node.name)
        if _PARSERS & (node.strict_imports | node.tolerant_imports):
            todo.append("unicodedata")
        for n in ast.walk(node.tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str):
                todo.extend(m for text, m in _TEXT.items() if text in n.value)
            for field in ("id", "attr", "name"):
                if getattr(n, field, None) in _NAMES:
                    todo.append(_NAMES[getattr(n, field)])

    reached: Set[str] = set()
    while todo:
        name = todo.pop()
        if name in reached:
            continue
        reached.add(name)
        if "." in name:
            todo.append(name.rpartition(".")[0])
        todo.extend(_IMPLIED.get(name, ()))
        node = nodes.get(name)
        if node is None:
            if name in _TOOLS and on_disk(name):
                return nothing  # not analysed, so its needs are unknown
            continue
        todo.extend(
            _needed(node) if in_stdlib(node)
            else node.strict_imports | node.tolerant_imports
        )

    extensions = frozenset(
        n.name for n in graph.ext_libs if in_stdlib(n) and n.name not in reached
    )
    tops = {name.split(".")[0] for name in reached}
    return extensions, frozenset(t for t in _TOOLS - tops if on_disk(t))
