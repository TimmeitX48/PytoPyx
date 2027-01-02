"""Tells which functions of a module are calculated in C and what is not, and why.

The report is made from the tree that is about to be printed, with the types
Cython is going to see (:meth:`pytopyx.boxing.Boxer.ckind`), so it cannot
promise more than the generated code does.  Only operations count, those in
loops more: one in a loop ten times, one in a loop inside it a hundred times.
"""

from __future__ import annotations

import ast
import tokenize
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Set, Tuple

from .arrays import CASTS
from .boxing import _NO_FACTS, OBJECT_MARK, WIDE_MARK, Boxer
from .prover import FastBody, FuncNode, FunctionFacts, _args_of, char_compare, is_range_call

#: At least this share of the operations makes a function "c" and "partly".
IN_C, PARTLY = 0.9, 0.2
#: Lines named per function, the ones that run most often first.
MAX_LINES = 8

_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.Lambda)

#: why an operation is left to Python -> what the command line says about it.
WHY = {
    "int": "{name} is an int without known bounds",
    "arg": "the type of the argument {name} is not known",
    "global": "{name} is a variable of the module",
    "object": "{name} is a Python object",
    "item": "elements of {name} are Python objects",
    "attribute": "{name} is an attribute of an object",
    "call": "{name}() is called through Python",
    "loop": "goes through Python objects",
    "comprehension": "comprehensions and lambda run in Python",
    "operator": "the operator follows the rules of Python",
    "large": "the result may not fit into 64 bits",
}
_KIND_TEXT = {
    "int": "int", "float": "float", "str": "str", "bytes": "bytes",
    "floats": "list of floats", "array": "numpy array",
}
_STATE_TEXT = {"c": "in C", "partly": "partly in C", "python": "in Python"}


class _Body:
    """Counts the operations of one body of a function."""

    def __init__(self, boxer: Boxer, facts: FunctionFacts, outer: FunctionFacts,
                 names: Dict[str, str]) -> None:
        self.boxer = boxer
        self.facts = facts
        self.outer = outer
        #: C variable -> name in the source.
        self.names = names
        self.params: Set[str] = (
            {a.arg for a in _args_of(outer.node)} if outer.node is not None else set())
        self.in_c = self.in_python = 0.0
        #: line -> (weight, why, name)
        self.slow: Dict[int, Tuple[float, str, str]] = {}

    @property
    def share(self) -> float:
        total = self.in_c + self.in_python
        return self.in_c / total if total else 0.0

    def count(self, stmts: List[ast.stmt]) -> "_Body":
        saved, self.boxer.facts = self.boxer.facts, self.facts
        for s in stmts:
            self._visit(s, 1.0)
        self.boxer.facts = saved
        return self

    # -- what is a C number -------------------------------------------------
    def _is_c(self, node: ast.expr) -> bool:
        if self.boxer._is_char(node):
            return True
        kind = self.boxer.ckind(node)
        if kind != "?":
            return kind != "obj"
        if isinstance(node, ast.Call):
            return self._calls_c(node)
        if isinstance(node, (ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.IfExp)):
            return all(
                self._is_c(n) for n in ast.iter_child_nodes(node) if isinstance(n, ast.expr))
        if isinstance(node, ast.Compare):
            return self._compares_c(node)
        return isinstance(node, ast.NamedExpr) and self._is_c(node.value)

    def _calls_c(self, node: ast.Call) -> bool:
        f = node.func
        name = ast.unparse(f)
        if name.startswith("_ptp_") or name in CASTS or name in ("len", "ord", WIDE_MARK):
            return True
        if self.boxer.types.c_functions.get(name):
            return True
        if isinstance(f, ast.Attribute):
            return self.boxer._is_char(f.value)
        return name in ("min", "max", "abs", "float", "bool") and bool(node.args) and all(
            map(self._is_c, node.args))

    def _compares_c(self, node: ast.Compare) -> bool:
        return all(map(self._is_c, (node.left, *node.comparators))) or bool(
            char_compare(node, self.boxer._is_char, self.boxer._is_text))

    # -- counting -----------------------------------------------------------
    def _add(self, node: ast.AST, weight: float, in_c: bool, why=None) -> None:
        if in_c:
            self.in_c += weight
            return
        self.in_python += weight
        line = getattr(node, "lineno", 0)
        reason, name = why or self._why(node)
        if line and weight > self.slow.get(line, (0.0,))[0]:
            self.slow[line] = (weight, reason, name)

    def _visit(self, node: ast.AST, weight: float) -> None:
        if isinstance(node, (*FuncNode, ast.ClassDef)):
            return
        if isinstance(node, _COMPREHENSIONS):
            self._add(node, weight * 10, False, ("comprehension", ""))
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            self._loop(node, weight)
            return
        if isinstance(node, ast.While):
            self._visit(node.test, weight * 10)
            self._all(node.body, weight * 10)
            self._all(node.orelse, weight)
            return
        if isinstance(node, ast.BinOp):
            self._add(node, weight, self._is_c(node))
        elif isinstance(node, ast.AugAssign):
            self._add(node, weight, self._is_c(node.target) and self._is_c(node.value))
        elif isinstance(node, ast.Compare):
            if not all(isinstance(op, (ast.Is, ast.IsNot)) for op in node.ops):
                self._add(node, weight, self._compares_c(node))
        elif isinstance(node, ast.Call):
            self._call(node, weight)
            return
        elif isinstance(node, ast.Subscript):
            if not isinstance(node.slice, ast.Slice):
                self._add(node, weight, self._is_c(node))
        elif isinstance(node, ast.Attribute):
            if node.attr != "shape":
                self._add(node, weight, self.boxer._is_float_attr(node))
        self._all(ast.iter_child_nodes(node), weight)

    def _all(self, nodes, weight: float) -> None:
        for n in nodes:
            self._visit(n, weight)

    def _loop(self, node: ast.For, weight: float) -> None:
        target = node.target
        name = target.id if isinstance(target, ast.Name) else ""
        if is_range_call(node.iter):  # counting is not what the loop is for
            self._all(node.iter.args, weight)
        else:
            self._add(node, weight * 10, self.facts.kinds.get(name) == "char", ("loop", ""))
            self._visit(node.iter, weight)
        self._all(node.body, weight * 10)
        self._all(node.orelse, weight)

    def _call(self, node: ast.Call, weight: float) -> None:
        name = ast.unparse(node.func)
        if name not in (OBJECT_MARK, WIDE_MARK, "len", "ord"):
            self._add(node, weight, self._calls_c(node))
        # ``a.b()``: the attribute belongs to the call.
        if isinstance(node.func, ast.Attribute) and not isinstance(node.func.value, ast.Name):
            self._visit(node.func.value, weight)
        self._all(node.args, weight)
        self._all((k.value for k in node.keywords), weight)

    # -- reasons ------------------------------------------------------------
    def _why(self, node: ast.AST) -> Tuple[str, str]:
        if isinstance(node, ast.Call):
            return "call", self._text(node.func)
        if isinstance(node, ast.Subscript):
            return "item", self._text(node.value)
        if isinstance(node, ast.Attribute):
            return "attribute", self._text(node)
        reasons = [self._cause(p) for p in self._operands(node)]
        for wanted in ("call", "int", "arg", "item", "attribute", "global", "object"):
            for reason in reasons:
                if reason and reason[0] == wanted:
                    return reason
        op = getattr(node, "op", None)
        if isinstance(op, (ast.FloorDiv, ast.Mod, ast.Pow)):
            return "operator", ""
        return "large", ""

    def _operands(self, node: ast.AST) -> Iterator[ast.expr]:
        if isinstance(node, ast.BinOp):
            parts = [node.left, node.right]
        elif isinstance(node, ast.AugAssign):
            parts = [node.target, node.value]
        elif isinstance(node, ast.Compare):
            parts = [node.left, *node.comparators]
        elif isinstance(node, (ast.UnaryOp, ast.BoolOp, ast.IfExp)):
            parts = [n for n in ast.iter_child_nodes(node) if isinstance(n, ast.expr)]
        else:
            yield node
            return
        for p in parts:
            yield from self._operands(p)

    def _cause(self, node: ast.expr) -> Optional[Tuple[str, str]]:
        """Why *node* is no C number, None if it is one."""
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == OBJECT_MARK:
            found = [self._cause(p) for p in self._operands(node.args[0])]
            return next(filter(None, found), None)
        if self._is_c(node) or isinstance(node, ast.Constant):
            return None
        if not isinstance(node, ast.Name):
            return self._why(node) if isinstance(
                node, (ast.Call, ast.Subscript, ast.Attribute)) else ("object", self._text(node))
        name = self._source_name(node.id)
        if node.id in self.facts.ints or name in self.facts.ints:
            return "int", name
        if name in self.params:
            return "arg", name
        return "object" if name in self.outer.shadow else "global", name

    def _source_name(self, name: str) -> str:
        if name.endswith("__o") and name[:-3] in self.outer.kinds:
            return name[:-3]
        return self.names.get(name, name)

    def _text(self, node: ast.expr) -> str:
        """*node* as it is written in the source."""
        while isinstance(node, ast.Call) and getattr(node.func, "id", "") == OBJECT_MARK:
            node = node.args[0]
        if not isinstance(node, (ast.Name, ast.Attribute)):
            return "..."
        if isinstance(node, ast.Name):
            return self._source_name(node.id)
        return f"{self._text(node.value)}.{node.attr}"


def _has_loop(stmts: List[ast.stmt]) -> bool:
    return any(
        isinstance(n, (ast.For, ast.AsyncFor, ast.While, *_COMPREHENSIONS))
        for s in stmts if not isinstance(s, (*FuncNode, ast.ClassDef)) for n in ast.walk(s))


def _conditions(facts: FunctionFacts, fast: FastBody) -> Dict[str, str]:
    """What the arguments have to be for the body *fast*."""
    params = {a.arg for a in _args_of(facts.node)}

    def kind(check: str) -> str:
        if "_ptp_is_array" in check:
            return "array"
        if check.startswith("(type({0}) is float"):
            return "float"
        check = check.split()[0]
        return {"small": "int", "number": "float"}.get(check, check)

    return {n: kind(k) for n, (_, k) in fast.checks.items() if n in params}


def _merged(conditions: List[Dict[str, str]]) -> List[dict]:
    """Alternatives for the same arguments as one list."""
    first = conditions[0]
    same = [c for c in conditions if c.keys() == first.keys()]
    return [{"name": n, "kinds": list(dict.fromkeys(c[n] for c in same))} for n in first]


def measure(tree: ast.Module, boxer: Boxer, source: List[str]) -> dict:
    """The report about *tree*, which *boxer* has just visited."""
    functions, others = [], 0

    def add(name: str, line: int, body: _Body, when: List[dict], note: str = "") -> None:
        share = body.share
        # What runs ten times less often than another line does not matter.
        often = max([w for w, _, _ in body.slow.values()], default=0.0) / 10
        slow = sorted(
            ((n, s) for n, s in body.slow.items() if s[0] > often),
            key=lambda item: (-item[1][0], item[0]))[:MAX_LINES]
        functions.append({
            "name": name, "line": line,
            "state": "c" if share >= IN_C else "partly" if share >= PARTLY else "python",
            "when": when, "note": note,
            "slow": [
                {"line": n, "why": why, "name": detail,
                 "text": source[n - 1].strip() if n <= len(source) else ""}
                for n, (_, why, detail) in sorted(slow)],
        })

    top = [s for s in tree.body if not isinstance(s, (*FuncNode, ast.ClassDef))]
    if any(isinstance(n, (ast.For, ast.While)) for s in top for n in ast.walk(s)):
        body = _Body(boxer, _NO_FACTS, _NO_FACTS, {}).count(top)
        if body.in_python:
            add("", 0, body, [], "module")
    for facts in sorted(boxer.types._facts, key=lambda f: f.node.lineno):
        stmts = facts.node.body
        best, when = _Body(boxer, facts, facts, {}).count(stmts), []
        fast = [
            (_Body(boxer, f.facts, facts, f.renamed).count(f.node.body), _conditions(facts, f))
            for f in facts.fast_bodies]
        top_share = max([b.share for b, _ in fast], default=0.0)
        if top_share > best.share:
            good = [(b, c) for b, c in fast if b.share >= top_share - 0.05]
            best, when = good[0][0], _merged([c for _, c in good])
        if best.in_c < 2 and not _has_loop(stmts) or not (best.in_c or best.in_python):
            others += 1
            continue
        add(facts.qual, facts.node.lineno, best, when)
    return {"functions": functions, "others": others}


def speed_report(source: "str | Path", *, exact: bool = False, cross_module: bool = False) -> dict:
    """Translate *source* and report how much of it runs in C.

    ``functions``: for each function with calculations or loops its ``name``
    ("" is the code outside of functions), ``line``, ``state`` ("c", "partly"
    or "python"), ``when`` (types the arguments need for that) and ``slow``,
    the lines left to Python with a key of :data:`WHY`.  ``others`` is the
    number of functions that have neither.
    """
    from .translator import Translator

    translator = Translator(
        trust_annotations=not exact, cross_module=cross_module, report_speed=True)
    translator.translate(source)
    return translator.speed


def read_lines(path: Path) -> List[str]:
    with tokenize.open(str(path)) as f:
        return f.read().splitlines()


def as_text(report: dict) -> str:
    """The report for the command line."""
    out = ["Speed:"]
    width = max([len(f["name"] or "<module>") for f in report["functions"]], default=0)
    for f in report["functions"]:
        when = ", ".join(
            f"{w['name']}: {' or '.join(_KIND_TEXT[k] for k in w['kinds'])}" for w in f["when"])
        out.append(f"  {f['name'] or '<module>':<{width}}  {_STATE_TEXT[f['state']]}"
                   + (f" for {when}" if when else ""))
        if f["note"] == "module":
            out.append("      variables outside of functions are Python objects, "
                       "move the loop into a function")
            continue
        for s in f["slow"] if f["state"] != "c" else ():
            out.append(f"      line {s['line']}: {s['text']}")
            out.append(f"          {WHY[s['why']].format(name=s['name'])}")
    if report["others"]:
        out.append(f"  functions without loops and calculations: {report['others']}")
    return "\n".join(out)
