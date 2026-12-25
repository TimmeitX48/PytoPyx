"""AST pass 3, Rust target: PyO3 backend source generation.

``RustRenderer`` walks an already-inferred module AST and emits a ``lib.rs``
for PyO3 (``#[pymodule]`` + ``#[pyfunction]``) that mirrors the module API
while compiling only *hot* functions — pure arithmetic over typed locals,
``range`` loops, conditionals and comparisons — to native Rust.

Everything that cannot be compiled natively keeps its exact Python behaviour
through a slow path: a verbatim ``_<stem>_slow`` copy of the original module is
shipped next to the ``.pyd`` and every non-compiled function or module-level
member is re-exported from it (the numpy/scipy speedup pattern).  Thanks to
that the compiled module remains fully importable and semantically faithful
even when only part of its body is hot.

Semantic notes (v1):
  * ``int`` operands are ``i64``; values outside ``i64`` or arithmetic that
    overflows differ from CPython's arbitrary-precision ints (same caveat as
    Cython-typed ``int``).
  * ``/`` always widens to ``f64`` (Python true division); integer floor
    division/modulo are emulated to match CPython's signs for negatives.
  * integer division/modulo by a non-constant zero is rejected (Rust would
    panic instead of raising ``ZeroDivisionError``).
  * only ``range`` with a constant/unchanged bound and unit step compiles;
    ``while``, ``yield``, ``try``, ``with``, calls, subscripts and attributes
    all fall back to the slow module.
"""

from __future__ import annotations

import ast
import enum
import re
from typing import Dict, List, Optional, Tuple

from . import generator as _generator
from .models import FunctionInfo

# ---------------------------------------------------------------------------
# Native type mapping
# ---------------------------------------------------------------------------


class _T(enum.Enum):
    """Rust native expression kind."""

    B = "bool"
    I = "i64"
    F = "f64"


_RS_TYPE_FROM_CYTHON = {
    "int": _T.I,
    "double": _T.F,
    "float": _T.F,
    "bint": _T.B,
    "bool": _T.B,
}

_RUST_KEYWORDS = frozenset(
    {
        "abstract",
        "as",
        "async",
        "await",
        "become",
        "box",
        "break",
        "const",
        "continue",
        "crate",
        "do",
        "dyn",
        "else",
        "enum",
        "extern",
        "false",
        "final",
        "fn",
        "for",
        "if",
        "impl",
        "in",
        "let",
        "loop",
        "macro",
        "match",
        "mod",
        "move",
        "mut",
        "override",
        "priv",
        "pub",
        "ref",
        "return",
        "self",
        "Self",
        "static",
        "struct",
        "super",
        "trait",
        "true",
        "type",
        "typeof",
        "unsafe",
        "unsized",
        "use",
        "virtual",
        "where",
        "while",
        "yield",
    }
)

_CMP_RS = {
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
    ast.Eq: "==",
    ast.NotEq: "!=",
}
_BINOP_RS = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*"}


def _valid_rust_ident(name: str) -> bool:
    """True if *name* can be used verbatim as a Rust identifier."""
    if name in _RUST_KEYWORDS:
        return False
    return bool(re.fullmatch(r"[a-z_][a-z0-9_]*", name))


def _ends_with_return(stmt: ast.stmt) -> bool:
    """True when every path through *stmt* ends in a ``return``.

    Accepts plain returns and if/elif/else chains whose branches all finish in
    a return (recursively), so ``def classify(x): if ... return 1 ... else ...
    return -1`` — whose last top-level statement is the ``if``, not a bare
    ``return`` — can still be compiled natively.
    """
    if isinstance(stmt, ast.Return):
        return True
    if isinstance(stmt, ast.If) and stmt.orelse:
        return _ends_with_return(stmt.body[-1]) and _ends_with_return(
            stmt.orelse[-1]
        )
    return False


def _snake(name: str) -> str:
    """Turn a Python identifier into a safe Rust-style identifier."""
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s).lower()
    s = re.sub(r"[^a-z0-9_]", "_", s) or "_fn"
    if s[0].isdigit():
        s = "f_" + s
    return s


def _module_ident(module_name: str) -> str:
    """Sanitize a module title into a Rust identifier for the ``#[pymodule]``."""
    ident = re.sub(r"[^a-zA-Z0-9_]", "_", module_name)
    if not ident:
        ident = "pytopyx_module"
    if ident[0].isdigit():
        ident = "m" + ident
    return ident


def _snake_unique(py_names: List[str]) -> Dict[str, str]:
    """Map Python function names to distinct Rust identifiers."""
    out: Dict[str, str] = {}
    used = set()
    for py_name in py_names:
        cand = _snake(py_name)
        i = 1
        while cand in used:
            i += 1
            cand = f"{_snake(py_name)}_{i}"
        used.add(cand)
        out[py_name] = cand
    return out


# ---------------------------------------------------------------------------
# Native body emitter
# ---------------------------------------------------------------------------


class _Reject(Exception):
    """Raised internally to backtrack a function to the slow path."""


def _const_expr(value) -> Optional[Tuple[str, _T]]:
    if isinstance(value, bool):
        return ("true" if value else "false", _T.B)
    if isinstance(value, int):
        if -2**63 <= value < 2**63:
            return (str(value), _T.I)
        return None
    if isinstance(value, float):
        return (repr(value), _T.F)
    return None


def _coerce(text: str, got: _T, want: _T) -> str:
    if got == want:
        return text
    if want is _T.F and got is _T.I:
        return f"({text} as f64)"
    raise _Reject


class _NativeEmitter:
    """Emit native Rust for a single hot function (all-or-nothing)."""

    def __init__(self, func: ast.FunctionDef, info: FunctionInfo) -> None:
        self.func = func
        self.info = info
        self.known: Dict[str, _T] = {}
        self.declared = set()
        self._bounds: List[str] = []

    # -- top-level ---------------------------------------------------------

    def emit(self) -> Optional[str]:
        if self.func.decorator_list:
            raise _Reject
        args = self.func.args
        if args.posonlyargs or args.vararg or args.kwonlyargs or args.kwarg:
            raise _Reject
        if args.defaults:
            raise _Reject
        for a in args.args:
            if not _valid_rust_ident(a.arg):
                raise _Reject
            cy = self.info.arg_types.get(a.arg)
            t = _RS_TYPE_FROM_CYTHON.get(cy) if cy else None
            if t is None:
                raise _Reject
            self.known[a.arg] = t

        ret = self.info.return_type
        self.ret_t = _RS_TYPE_FROM_CYTHON.get(ret) if ret else None
        if self.ret_t is None:
            raise _Reject

        body = self.func.body
        if not body or not _ends_with_return(body[-1]):
            raise _Reject

        lines: List[str] = []
        for idx, stmt in enumerate(body):
            block, ok = self._stmt(stmt)
            if not ok:
                raise _Reject
            lines.extend(block)
            self._check_trailing_bounds(body, idx)
        return "\n".join(lines)

    def _check_trailing_bounds(self, body: List[ast.stmt], upto: int) -> None:
        """Reject hot compilation when a loop variable is read after the loop.

        CPython keeps ``i`` live after ``for i in range(...)``; Rust scopes it
        to the loop, so a trailing use must push the function to the slow path.
        """
        if not self._bounds:
            return
        for stmt in body[upto + 1 :]:
            for child in ast.walk(stmt):
                if isinstance(child, ast.Name) and child.id in self._bounds:
                    raise _Reject

    def _final_return_type(self) -> _T:
        return self.ret_t

    # -- statements --------------------------------------------------------

    def _stmt(self, node: ast.stmt) -> Tuple[List[str], bool]:
        try:
            return self._stmt_or_reject(node)
        except _Reject:
            return ([], False)

    def _stmt_or_reject(self, node: ast.stmt) -> Tuple[List[str], bool]:
        if isinstance(node, ast.Pass):
            return (["# pass"], True)
        if isinstance(node, ast.Assign):
            return self._assign(node)
        if isinstance(node, ast.AugAssign):
            return self._aug_assign(node)
        if isinstance(node, ast.Return):
            val, t = self._expr(node.value)
            if t is not self.ret_t:
                raise _Reject
            return ([f"return Ok({val});"], True)
        if isinstance(node, ast.Expr):
            val, _ = self._expr(node.value)
            return ([f"let _ = {val};"], True)
        if isinstance(node, ast.If):
            return self._if_stmt(node)
        if isinstance(node, ast.For):
            return self._for_stmt(node)
        if isinstance(node, ast.While):
            return self._while_stmt(node)
        if isinstance(node, (ast.Break, ast.Continue)):
            return ([type(node).__name__.lower() + ";"], True)
        raise _Reject

    def _assign(self, node: ast.Assign) -> Tuple[List[str], bool]:
        if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            raise _Reject
        name = node.targets[0].id
        if name in self.known:
            # Re-assignment must keep the declared type.
            val, t = self._expr(node.value)
            _coerce(val, t, self.known[name])
            if t is not self.known[name]:
                raise _Reject
            return ([f"{name} = {val};"], True)
        val, t = self._expr(node.value)
        self.known[name] = t
        self.declared.add(name)
        return ([f"let mut {name}: {t.value} = {val};"], True)

    def _aug_assign(self, node: ast.AugAssign) -> Tuple[List[str], bool]:
        if not isinstance(node.target, ast.Name):
            raise _Reject
        name = node.target.id
        cur = self.known.get(name)
        if cur is None:
            raise _Reject
        val, t = self._expr(node.value)
        op = node.op
        if isinstance(op, (ast.Add, ast.Sub, ast.Mult)):
            _coerce(val, t, cur)
            if t is not cur:
                raise _Reject
            return ([f"{name} = {name} {_BINOP_RS[type(op)]} {val};"], True)
        if isinstance(op, ast.FloorDiv):
            if cur is not _T.I or t is not _T.I:
                raise _Reject
            return ([f"{name} = _pytopyx_pdiv({name}, {val});"], True)
        if isinstance(op, ast.Mod):
            if cur is not _T.I or t is not _T.I:
                raise _Reject
            return ([f"{name} = _pytopyx_pmod({name}, {val});"], True)
        raise _Reject

    def _if_stmt(self, node: ast.If) -> Tuple[List[str], bool]:
        lines: List[str] = []
        first = True
        cur: "ast.If | None" = node
        while True:
            test, t = self._expr(cur.test)
            if t is not _T.B:
                raise _Reject
            body_lines: List[str] = []
            for stmt in cur.body:
                block, ok = self._stmt(stmt)
                if not ok:
                    raise _Reject
                body_lines.extend(block)
            lines.append(("if " if first else "else if ") + f"{test} {{")
            lines.extend("    " + ln for ln in body_lines)
            lines.append("}")
            first = False
            if cur.orelse and len(cur.orelse) == 1 and isinstance(cur.orelse[0], ast.If):
                cur = cur.orelse[0]
                continue
            if cur.orelse:
                else_lines: List[str] = []
                for stmt in cur.orelse:
                    block, ok = self._stmt(stmt)
                    if not ok:
                        raise _Reject
                    else_lines.extend(block)
                lines.append("else {")
                lines.extend("    " + ln for ln in else_lines)
                lines.append("}")
            break
        return (lines, True)

    def _for_stmt(self, node: ast.For) -> Tuple[List[str], bool]:
        if not isinstance(node.target, ast.Name):
            raise _Reject
        start, stop = self._range_bounds(node.iter)
        if start is None:
            raise _Reject
        var = node.target.id
        if var in self.known:
            raise _Reject
        body_lines: List[str] = []
        self.known[var] = _T.I
        for stmt in node.body:
            block, ok = self._stmt(stmt)
            if not ok:
                raise _Reject
            body_lines.extend(block)
        if node.orelse:
            raise _Reject
        self._bounds.append(var)
        return (
            [f"for {var} in {start}..{stop} {{"]
            + ["    " + ln for ln in body_lines]
            + ["}"],
            True,
        )

    def _while_stmt(self, node: ast.While) -> Tuple[List[str], bool]:
        test, t = self._expr(node.test)
        if t is not _T.B:
            raise _Reject
        body_lines: List[str] = []
        for stmt in node.body:
            block, ok = self._stmt(stmt)
            if not ok:
                raise _Reject
            body_lines.extend(block)
        if node.orelse:
            raise _Reject
        return (
            [f"while {test} {{"]
            + ["    " + ln for ln in body_lines]
            + ["}"],
            True,
        )

    def _range_bounds(self, node: ast.expr) -> Tuple[Optional[str], str]:
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "range"
        ):
            return (None, "")
        args = node.args
        if not 1 <= len(args) <= 3:
            return (None, "")
        if len(args) == 3:
            third = self._opt_constant(args[2])
            if third != 1:
                return (None, "")
        if len(args) == 2:
            start = self._bound_expr(args[0])
            stop = self._bound_expr(args[1])
        else:
            start = "0"
            stop = self._bound_expr(args[0])
        if start is None or stop is None:
            return (None, "")
        return (start, stop)

    def _opt_constant(self, node: ast.expr) -> Optional[int]:
        if isinstance(node, ast.Constant) and isinstance(node.value, int):
            return node.value
        return None

    def _bound_expr(self, node: ast.expr) -> Optional[str]:
        """Compile a range bound: constant or a name that never changes."""
        if isinstance(node, ast.Constant):
            if not isinstance(node.value, int) or not -2**63 <= node.value < 2**63:
                return None
            return repr(node.value)
        if isinstance(node, ast.Name):
            t = self.known.get(node.id)
            if t is _T.I and node.id not in self.declared:
                return node.id
            if node.id in self._bounds:
                return node.id
        return None

    # -- expressions --------------------------------------------------------

    def _expr(self, node: ast.expr) -> Tuple[str, _T]:
        if isinstance(node, ast.Constant):
            got = _const_expr(node.value)
            if got is None:
                raise _Reject
            return got
        if isinstance(node, ast.Name):
            t = self.known.get(node.id)
            if t is None:
                raise _Reject
            return (node.id, t)
        if isinstance(node, ast.UnaryOp):
            return self._unary(node)
        if isinstance(node, ast.BinOp):
            return self._binop(node)
        if isinstance(node, ast.Compare):
            return self._compare(node)
        if isinstance(node, ast.BoolOp):
            return self._boolop(node)
        raise _Reject

    def _unary(self, node: ast.UnaryOp) -> Tuple[str, _T]:
        inner, t = self._expr(node.operand)
        if isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant):
            if t is not _T.B:
                return (f"-{inner}", t)
        if isinstance(node.op, ast.UAdd):
            return (inner, t)
        if isinstance(node.op, ast.USub):
            if t is _T.B:
                raise _Reject
            return (f"(-({inner}))", t)
        if isinstance(node.op, ast.Not):
            if t is not _T.B:
                raise _Reject
            return (f"!({inner})", _T.B)
        raise _Reject

    def _binop(self, node: ast.BinOp) -> Tuple[str, _T]:
        left, lt = self._expr(node.left)
        right, rt = self._expr(node.right)
        op = node.op
        if isinstance(op, ast.Div):
            if lt in (_T.I, _T.F) and rt in (_T.I, _T.F):
                # True division always widens to f64; on zero divisor this
                # yields inf (matching Cython's compiled `double / double`,
                # without panicking).
                return (f"(({left} as f64) / ({right} as f64))", _T.F)
            raise _Reject
        if isinstance(op, ast.FloorDiv):
            if lt is _T.I and rt is _T.I:
                self._check_zero(node.right)
                return (f"_pytopyx_pdiv({left}, {right})", _T.I)
            raise _Reject
        if isinstance(op, ast.Mod):
            if lt is _T.I and rt is _T.I:
                self._check_zero(node.right)
                return (f"_pytopyx_pmod({left}, {right})", _T.I)
            raise _Reject
        if isinstance(op, ast.Pow):
            if lt is _T.F and rt is _T.F:
                return (f"(({left}).powf({right}))", _T.F)
            raise _Reject
        if type(op) in _BINOP_RS:
            if lt in (_T.I, _T.F) and rt in (_T.I, _T.F):
                want = _T.I if (lt is _T.I and rt is _T.I) else _T.F
                l2 = _coerce(left, lt, want)
                r2 = _coerce(right, rt, want)
                return (f"({l2} {_BINOP_RS[type(op)]} {r2})", want)
            raise _Reject
        raise _Reject

    def _check_zero(self, node: ast.expr) -> None:
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool):
                raise _Reject
            if isinstance(node.value, (int, float)) and node.value == 0:
                raise _Reject
            return
        raise _Reject

    def _compare(self, node: ast.Compare) -> Tuple[str, _T]:
        if len(node.ops) != 1:
            raise _Reject
        left, lt = self._expr(node.left)
        right, rt = self._expr(node.comparators[0])
        op_rs = _CMP_RS.get(type(node.ops[0]))
        if op_rs is None:
            raise _Reject
        if lt is _T.B and rt is _T.B:
            return (f"({left} {op_rs} {right})", _T.B)
        if lt in (_T.I, _T.F) and rt in (_T.I, _T.F):
            want = _T.I if (lt is _T.I and rt is _T.I) else _T.F
            l2 = _coerce(left, lt, want)
            r2 = _coerce(right, rt, want)
            return (f"({l2} {op_rs} {r2})", _T.B)
        raise _Reject

    def _boolop(self, node: ast.BoolOp) -> Tuple[str, _T]:
        if not isinstance(node.op, (ast.And, ast.Or)):
            raise _Reject
        parts: List[str] = []
        for value in node.values:
            text, t = self._expr(value)
            if t is not _T.B:
                raise _Reject
            parts.append(text)
        sep = " && " if isinstance(node.op, ast.And) else " || "
        return (f"({sep.join(parts)})", _T.B)


# ---------------------------------------------------------------------------
# Module renderer
# ---------------------------------------------------------------------------

_HEADER = """\
use pyo3::prelude::*;
use pyo3::types::{PyAny, PyDict, PyTuple};

// PytoPyx-generated PyO3 module for the Rust backend (hybrid native/slow).

#[inline]
#[allow(dead_code)]
fn _pytopyx_pdiv(a: i64, b: i64) -> i64 {{
    let mut q = a / b;
    let r = a % b;
    if r != 0 && ((r < 0) != (b < 0)) {{
        q -= 1;
    }}
    q
}}

#[inline]
#[allow(dead_code)]
fn _pytopyx_pmod(a: i64, b: i64) -> i64 {{
    let r = a % b;
    if r != 0 && ((r < 0) != (b < 0)) {{
        r + b
    }} else {{
        r
    }}
}}

"""

_PROXY_TMPL = """\
#[pyfunction(name = "{py_name}")]
#[pyo3(signature = (*args, **kwargs))]
fn {rs_name}<'py>(py: Python<'py>, args: &Bound<'py, PyTuple>, kwargs: Option<&Bound<'py, PyDict>>) -> PyResult<Bound<'py, PyAny>> {{
    let module = py.import("{slow_name}")?;
    let func = module.getattr("{py_name}")?;
    func.call(args, kwargs)
}}

"""

_MODULE_TMPL = """\
#[pymodule]
fn {module_ident}(m: &Bound<'_, PyModule>) -> PyResult<()> {{
{add_functions}{members}    Ok(())
}}

"""


def _fn_signature(info: FunctionInfo, params: List[ast.arg]) -> str:
    parts = []
    for param in params:
        cy = info.arg_types.get(param.arg)
        t = _RS_TYPE_FROM_CYTHON.get(cy) if cy else None
        parts.append(f"{param.arg}: {t.value}")
    return ", ".join(parts)


class RustRenderer:
    """Render a ``lib.rs`` module for the Rust/PyO3 backend."""

    def __init__(
        self,
        inferencer,
        module_name: str,
        slow_name: str,
    ) -> None:
        self.inferencer = inferencer
        self.module_ident = _module_ident(module_name)
        self.slow_name = slow_name
        self.need_slow = False
        self.functions: List[Tuple[ast.FunctionDef, FunctionInfo, Optional[str]]] = []

    def render(self, tree: ast.Module) -> str:
        funcs: List[ast.FunctionDef] = []
        members: List[str] = []
        for stmt in tree.body:
            if isinstance(stmt, ast.FunctionDef):
                funcs.append(stmt)
                continue
            if _generator._is_main_guard(stmt) and len(tree.body) > 1:
                continue
            if isinstance(stmt, ast.AsyncFunctionDef):
                continue
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    members.append(alias.asname or alias.name.split(".")[0])
                continue
            if isinstance(stmt, ast.ImportFrom):
                if any(a.name == "*" for a in stmt.names):
                    continue
                for alias in stmt.names:
                    members.append(alias.asname or alias.name)
                continue
            if isinstance(stmt, ast.ClassDef):
                members.append(stmt.name)
                continue
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        members.append(target.id)
                continue
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                members.append(stmt.target.id)
                continue

        # Note: `if __name__ == "__main__":` when it is the only top-level stmt
        # is *not* a member and would only be needed when the compiled module
        # is imported; it is skipped like the Cython backend skips it.

        py_names = [f.name for f in funcs]
        rs_by_py = _snake_unique(py_names)

        native_bodies: Dict[str, str] = {}
        for func in funcs:
            info = self.inferencer.function_of("<module>", func.name)
            em = _NativeEmitter(func, info) if info is not None else None
            body = None
            if em is not None:
                try:
                    body = em.emit()
                except _Reject:
                    body = None
            native_bodies[func.name] = body

        self.need_slow = (
            any(body is None for body in native_bodies.values()) or bool(members)
        )

        chunks: List[str] = []
        chunks.append(_HEADER)
        for func in funcs:
            body = native_bodies[func.name]
            rs = rs_by_py[func.name]
            if body is not None:
                info = self.inferencer.function_of("<module>", func.name)
                sig = _fn_signature(info, func.args.args)
                ret = _RS_TYPE_FROM_CYTHON[info.return_type].value
                chunks.append(
                    f"#[pyfunction(name = \"{func.name}\")]\n"
                    f"fn {rs}({sig}) -> PyResult<{ret}> {{\n{body}\n}}\n\n"
                )
            else:
                chunks.append(
                    _PROXY_TMPL.format(
                        py_name=func.name,
                        rs_name=rs,
                        slow_name=self.slow_name,
                    )
                )

        add_functions = "".join(
            f"    m.add_function(wrap_pyfunction!({rs_by_py[f.name]}, m)?)?;\n"
            for f in funcs
        )
        members_block = ""
        if members:
            members_block = (
                f"    let py = m.py();\n"
                f"    let _slow = py.import(\"{self.slow_name}\")?;\n"
                + "".join(
                    f"    m.add(\"{name}\", _slow.getattr(\"{name}\")?)?;\n"
                    for name in members
                )
            )
        chunks.append(
            _MODULE_TMPL.format(
                module_ident=self.module_ident,
                add_functions=add_functions,
                members=members_block,
            )
        )
        return "".join(chunks)