"""Conservative project-wide AST analysis and line-preserving source edits."""
from __future__ import annotations

import ast
import builtins
import copy
import io
import keyword
from pathlib import Path
import re
import secrets
import symtable
import tokenize

from .string_obfuscation.xor import decoded_names, decoder_assignment

FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
DEFINITION = FUNCTION + (ast.ClassDef,)
SCOPES = DEFINITION + (ast.Module,)
REFLECTION = {"locals", "globals", "vars", "eval", "exec", "pickle", "inspect",
              "__dict__", "__qualname__", "__name__", "__annotations__", "__slots__"}


def is_test(path):
    return (bool({"tests", "test"} & set(path.parts)) or
            path.name in {"conftest.py", "test.py"} or
            path.name.startswith("test_") or path.name.endswith("_test.py"))


def words(text):
    return set(re.findall(r"\w+", text))


class Module:
    def __init__(self, path, source):
        self.path = path
        self.source = source
        self.tree = ast.parse(source, str(path))
        self.tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
        self.lines = source.split("\n")
        self.starts = [0]
        for line in self.lines:
            self.starts.append(self.starts[-1] + len(line) + 1)
        self.docs = {n.body[0] for n in ast.walk(self.tree)
                     if isinstance(n, SCOPES) and ast.get_docstring(n, clean=False) is not None}

    def offset(self, row, byte):
        # AST uses UTF-8 byte offsets, tokenize uses character offsets.
        return self.starts[row - 1] + len(self.lines[row - 1].encode()[:byte].decode())

    def span(self, node):
        return (self.offset(node.lineno, node.col_offset),
                self.offset(node.end_lineno, node.end_col_offset))


class Plan:
    """A spelling has one replacement across all scopes, or is reserved everywhere."""
    def __init__(self, modules, whitelist=(), rename_modules=False, rename_public=False):
        self.keep = set(whitelist) | set(dir(builtins)) | set(keyword.kwlist)
        self.used = set()
        candidates = set()
        methods = set()
        relative = set()
        fixed = set(whitelist)
        for mod in modules:
            original = words(mod.source)
            self.used.update(original)
            if not rename_public:
                symbols = symtable.symtable(mod.source, str(mod.path), "exec")
                self.keep.update(s for s in symbols.get_identifiers() if not s.startswith("_"))
            # The usual entry guard does not inspect program symbols.
            guardless = re.sub(r"""if\s+__name__\s*==\s*['"]__main__['"]""", "", mod.source)
            test = is_test(mod.path)
            if test or words(guardless) & REFLECTION:
                self.keep.update(original)
                fixed.update(original)
            for node in ast.walk(mod.tree):
                for field in ("annotation", "returns"):
                    annotation = getattr(node, field, None)
                    if annotation is not None:
                        self.keep.update(n.id for n in ast.walk(annotation) if isinstance(n, ast.Name))
                if isinstance(node, DEFINITION):
                    candidates.add(node.name)
                    if node.decorator_list:
                        self.keep.add(node.name)
                    for param in getattr(node, "type_params", ()):
                        self.keep.add(param.name)
                if isinstance(node, ast.ClassDef):
                    if re.search(r"\b__[a-zA-Z]\w*(?<!__)\b", mod.source):
                        self.keep.add(node.name)  # class name affects private name mangling
                    for item in node.body:
                        if isinstance(item, FUNCTION):
                            methods.add(item.name)
                            if node.bases or node.keywords or (not rename_public and not item.name.startswith("_")):
                                self.keep.add(item.name)
                        elif isinstance(item, ast.ClassDef):
                            self.keep.add(item.name)
                        else:
                            self.keep.update(n.id for n in ast.walk(item)
                                             if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    candidates.add(node.id)
                elif isinstance(node, ast.arg):
                    self.keep.add(node.arg)
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and (
                        node.func.id in {"getattr", "setattr", "delattr", "hasattr"} and
                        len(node.args) > 1 and not isinstance(node.args[1], ast.Constant)):
                    self.keep.update(original)
                elif isinstance(node, (ast.Global, ast.Nonlocal)):
                    self.keep.update(node.names)
                elif isinstance(node, ast.ExceptHandler) and node.name:
                    self.keep.add(node.name)
                elif isinstance(node, ast.Attribute):
                    if not (isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"}):
                        self.keep.add(node.attr)
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    # Includes __all__, __slots__, forward references and literal reflection.
                    self.keep.update(words(node.value))
                    fixed.update(words(node.value))
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    for alias in node.names:
                        self.keep.update(alias.name.split("."))
                        fixed.update(alias.name.split("."))
                        if alias.asname:
                            self.keep.add(alias.asname)
                    if isinstance(node, ast.ImportFrom) and node.module:
                        self.keep.update(node.module.split("."))
                        if node.level and "." not in node.module and not test:
                            parent = mod.path.parent
                            for _ in range(node.level - 1):
                                parent = parent.parent
                            relative.add(parent / (node.module + ".py"))
                        else:
                            fixed.update(node.module.split("."))
                elif type(node).__name__.startswith("Match"):
                    for field in ("name", "rest"):
                        self.keep.add(getattr(node, field, None))
                    self.keep.update(getattr(node, "kwd_attrs", ()))
                elif type(node).__name__ == "TypeAlias":
                    self.keep.add(node.name.id)
                    self.keep.update(p.name for p in node.type_params)
        self.used.update(self.keep)
        self.names = {s: self.fresh() for s in sorted(candidates - self.keep)
                      if not s.startswith("__") and s.isascii()}
        self.methods = methods & self.names.keys()
        self.files = {}
        if rename_modules:
            for mod in modules:
                path = mod.path
                if (path in relative and (rename_public or path.stem.startswith("_"))
                        and path.stem not in fixed and not is_test(path)
                        and not path.stem.startswith("__") and path.stem.isascii()):
                    self.files[path] = path.with_name(self.fresh() + ".py")

    def fresh(self):
        while True:
            name = "_0x" + secrets.token_hex(5)
            if name not in self.used:
                self.used.add(name)
                return name


def build_sources(files):
    """Transform project modules together, keeping the compiler's module graph intact."""
    modules = {}
    for name, path in files.items():
        path = Path(path)
        if {"site-packages", "dist-packages", "vendor", "third_party"} & set(path.parts):
            continue
        with tokenize.open(path) as stream:
            modules[name] = Module(path, stream.read())
    plan = Plan(modules.values())
    return {name: transform(mod, plan, strings=True) for name, mod in modules.items()}


def check_tree(mod, result, plan, literals, strip, removed_header):
    """Undo only planned substitutions in memory and reject other syntax changes."""
    names = {new: old for old, new in plan.names.items()}
    files = {new.stem: old.stem for old, new in plan.files.items()}

    values = {name: value for value, name in literals.items()}

    class Restore(ast.NodeTransformer):
        def visit_Name(self, node):
            return ast.Constant(value=values[node.id]) if node.id in values else node

    tree = ast.parse(result, str(mod.path))
    if values:
        tree.body = [node for node in tree.body if decoded_names(node) != list(values)]
        Restore().visit(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            node.id = names.get(node.id, node.id)
        elif isinstance(node, DEFINITION):
            node.name = names.get(node.name, node.name)
        elif isinstance(node, ast.Attribute):
            node.attr = names.get(node.attr, node.attr)
        elif isinstance(node, ast.ImportFrom):
            node.module = files.get(node.module, node.module)
    expected = mod.tree
    if strip and mod.docs:
        expected = copy.deepcopy(mod.tree)
        for scope in ast.walk(expected):
            if not isinstance(scope, SCOPES) or ast.get_docstring(scope, clean=False) is None:
                continue
            doc = scope.body[0]
            if scope is expected and removed_header:
                scope.body.pop(0)
            elif doc.end_lineno != doc.lineno:
                scope.body[0] = ast.Expr(value=ast.Constant(value=0))
            else:
                scope.body[0] = ast.Pass()
    if ast.dump(tree) != ast.dump(expected):
        raise ValueError(f"Unexpected change to the syntax tree in {mod.path}")


def transform(mod, plan, strings=False, strip=False):
    edits = {}
    protected = set()
    literals = {}
    removed_header = False
    nodes = list(ast.walk(mod.tree))
    for node in nodes:
        # Literal patterns, annotations and f-string text have special grammar/semantics.
        if isinstance(node, ast.JoinedStr) or type(node).__name__ in {
            "MatchValue", "MatchMapping", "TemplateStr", "TypeAlias"
        }:
            protected.update(ast.walk(node))
        for field in ("annotation", "returns"):
            ann = getattr(node, field, None)
            if ann is not None:
                protected.update(ast.walk(ann))
    for doc in mod.docs:
        protected.add(doc.value)
        if strip:
            start, end = mod.span(doc)
            if doc is mod.tree.body[0] and not mod.source[end:].lstrip(" \t").startswith(";"):
                removed_header = True
                edits[start, end] = "\n" * mod.source[start:end].count("\n")
            else:
                edits[start, end] = "pass"
    if strip:
        for token in mod.tokens:
            if token.type == tokenize.COMMENT:
                row, col = token.start
                if row <= 2 and (token.string.startswith("#!") or re.search(r"coding[:=]", token.string)):
                    continue
                start = mod.starts[row - 1] + col
                edits[start, start + len(token.string)] = ""
    definitions = {}
    for node in nodes:
        if isinstance(node, DEFINITION) and node.name in plan.names:
            definitions[node.lineno, node.name] = plan.names[node.name]
        elif isinstance(node, ast.Name) and node.id in plan.names:
            edits[mod.span(node)] = plan.names[node.id]
        elif isinstance(node, ast.Attribute) and node.attr in plan.methods:
            end = mod.span(node)[1]
            edits[end - len(node.attr), end] = plan.names[node.attr]
        elif isinstance(node, ast.ImportFrom) and node.level and node.module:
            parent = mod.path.parent
            for _ in range(node.level - 1):
                parent = parent.parent
            dest = plan.files.get(parent / (node.module + ".py"))
            if dest:
                start, end = mod.span(node)
                for t in mod.tokens:
                    pos = mod.starts[t.start[0] - 1] + t.start[1]
                    if start <= pos < end and t.type == tokenize.NAME and t.string == node.module:
                        edits[pos, pos + len(t.string)] = dest.stem
                        break
        elif (strings and isinstance(node, ast.Constant) and isinstance(node.value, str)
              and node.kind is None and node not in protected):
            if node.value not in literals:
                literals[node.value] = plan.fresh()
            start, end = mod.span(node)
            # ``x if y else"text"`` needs no spaces, a name does.
            before = " " * (start > 0 and mod.source[start - 1].isidentifier())
            after = " " * mod.source[end:end + 1].isidentifier()
            edits[start, end] = before + literals[node.value] + after
    previous = None
    for token in mod.tokens:
        if token.type == tokenize.NAME and previous in {"def", "class"}:
            new = definitions.get((token.start[0], token.string))
            if new:
                start = mod.starts[token.start[0] - 1] + token.start[1]
                edits[start, start + len(token.string)] = new
        previous = token.string

    parts = []
    cursor = 0
    for (start, end), replacement in sorted(edits.items(), key=lambda item: (item[0][0], -item[0][1])):
        if start < cursor:
            continue
        old = mod.source[start:end]
        parts.append(mod.source[cursor:start])
        if "\n" in old and replacement and not replacement.isspace():
            value = "0" if replacement == "pass" else replacement
            replacement = "(" + value + "\n" * old.count("\n") + ")"
        parts.append(replacement)
        cursor = end
    parts.append(mod.source[cursor:])
    result = "".join(parts)
    if literals:
        header = [n for n in mod.tree.body if n in mod.docs or
                  (isinstance(n, ast.ImportFrom) and n.module == "__future__")]
        inserted = header[-1].end_lineno + 1 if header else min(
            [mod.tree.body[0].lineno] + [d.lineno for d in getattr(mod.tree.body[0], "decorator_list", [])])
        if header and any(n not in header and n.lineno < inserted for n in mod.tree.body):
            raise ValueError(f"{mod.path}: separate the module header and statements onto distinct lines")
        lines = result.split("\n")
        lines.insert(inserted - 1, decoder_assignment(literals))
        result = "\n".join(lines)
    compile(result, str(mod.path), "exec", dont_inherit=True)
    check_tree(mod, result, plan, literals, strip, removed_header)
    return result
