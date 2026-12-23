"""Unit tests for the TypeInferencer pass (pure-AST, no Cython needed)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from pytopyx.imports import ModuleResolver
from pytopyx.inferencer import TypeInferencer


def infer(code: str) -> TypeInferencer:
    tree = ast.parse(code)
    ti = TypeInferencer()
    # Bind a resolver so real `import numpy as np` statements are recognized.
    resolver = ModuleResolver(Path("__main__.py")).collect(tree)
    ti.bind_resolver(resolver)
    ti.infer(tree)
    return ti


def var_type(ti: TypeInferencer, scope: str, name: str) -> str | None:
    info = ti.type_of(scope, name)
    return info.cython_type if info else None


def fn_type(ti: TypeInferencer, scope: str, name: str) -> str | None:
    info = ti.function_of(scope, name)
    return info.return_type if info else None


class TestLiteralAssignments:
    def test_int_literal(self):
        ti = infer("x = 42")
        assert var_type(ti, "<module>", "x") == "int"

    def test_float_literal(self):
        ti = infer("y = 3.14")
        assert var_type(ti, "<module>", "y") == "double"

    def test_str_literal(self):
        ti = infer('name = "hello"')
        assert var_type(ti, "<module>", "name") == "str"

    def test_mixed_sequence_not_typed(self):
        ti = infer("x = [1, 'a']")
        assert var_type(ti, "<module>", "x") is None

    def test_arithmetic_promotes_to_double(self):
        ti = infer("x = 1 + 2.0")
        assert var_type(ti, "<module>", "x") == "double"


class TestFunctionReturnTypes:
    def test_int_return(self):
        ti = infer("def f(a):\n    return 5")
        assert fn_type(ti, "<module>", "f") == "int"

    def test_double_return(self):
        ti = infer("def f(a):\n    return a * 2.5")
        assert fn_type(ti, "<module>", "f") == "double"

    def test_multiple_types_untyped(self):
        ti = infer("def f(flag):\n    if flag:\n        return 1\n    return 'x'")
        assert fn_type(ti, "<module>", "f") is None


class TestArgumentClassification:
    def test_numeric_arg(self):
        ti = infer("def f(a, b):\n    return a + b")
        info = ti.function_of("<module>", "f")
        assert info.arg_types == {"a": "double", "b": "double"}

    def test_string_arg(self):
        ti = infer("def g(name):\n    return 'hi ' + name")
        info = ti.function_of("<module>", "g")
        assert info.arg_types.get("name") == "str"

    def test_unused_arg_untyped(self):
        ti = infer("def h(a):\n    return 1")
        info = ti.function_of("<module>", "h")
        assert "a" not in info.arg_types


class TestRangeLoops:
    def test_range_loop_var_is_int(self):
        ti = infer("def f():\n    for i in range(10):\n        pass")
        assert var_type(ti, "f", "i") == "int"


class TestNumpy:
    def test_1d_memoryview(self):
        ti = infer(
            "import numpy as np\n"
            "def f(n):\n"
            "    a = np.zeros(n)\n"
            "    return a"
        )
        assert var_type(ti, "f", "a") == "double[:]"

    def test_2d_memoryview(self):
        ti = infer(
            "import numpy as np\n"
            "def f(n, m):\n"
            "    a = np.zeros((n, m))\n"
            "    return a"
        )
        assert var_type(ti, "f", "a") == "double[:, :]"

    def test_numpy_import_required(self):
        # Without an `import numpy`, an unknown alias is not treated as numpy.
        ti = infer("def f():\n    a = np.zeros(3)\n    a = 1\n    return a")
        assert var_type(ti, "f", "a") == "int"
        assert ti.type_of("f", "a") is not None

    def test_empty_memoryview(self):
        ti = infer(
            "import numpy as np\n"
            "def f(n):\n"
            "    a = np.empty(n)\n"
            "    return a"
        )
        assert var_type(ti, "f", "a") == "double[:]"

    def test_full_float_memoryview(self):
        ti = infer(
            "import numpy as np\n"
            "def f(n):\n"
            "    a = np.full(n, 2.5)\n"
            "    return a"
        )
        assert var_type(ti, "f", "a") == "double[:]"

    def test_linspace_memoryview(self):
        ti = infer(
            "import numpy as np\n"
            "def f():\n"
            "    a = np.linspace(0, 1, 10)\n"
            "    return a"
        )
        assert var_type(ti, "f", "a") == "double[:]"

    def test_linspace_2d_ndim_shape(self):
        ti = infer(
            "import numpy as np\n"
            "def f():\n"
            "    a = np.zeros((3, 4))\n"
            "    n = len(a)\n"
            "    return n"
        )
        assert var_type(ti, "f", "a") == "double[:, :]"


class TestExplicitAnnotations:
    def test_ann_assign(self):
        ti = infer("x: int = 5")
        assert var_type(ti, "<module>", "x") == "int"


class TestBinOpSafety:
    def test_path_division_not_typed_as_str(self):
        # `Path(...) / 'frontend'` is an object division; must NOT become str.
        code = "d = Path(__file__).resolve().parent.parent / 'frontend'"
        ti = infer(code)
        assert var_type(ti, "<module>", "d") is None

    def test_object_attr_binop_not_promoted(self):
        # `obj.value / 2` - the untyped side is not a variable slot -> untyped.
        code = "def f(obj):\n    r = obj.value / 2\n    return r\n"
        ti = infer(code)
        assert fn_type(ti, "<module>", "f") is None

    def test_one_sided_numeric_promotion_kept(self):
        # `self.x * k`: the typed side is a Name and the untyped side is a
        # self-attribute -> still promoted to double.
        code = (
            "class Point:\n"
            "    def __init__(self, x):\n        self.x = x\n"
            "    def scale(self, k):\n        self.x = self.x * k\n"
        )
        ti = infer(code)
        ci = ti.classes["Point"]
        assert ci.attrs == {"x": "double"}


class TestNestedFunctions:
    def test_nested_registered_in_parent(self):
        ti = infer("def outer():\n    def inner(x):\n        return x + 1\n    return inner(1)")
        inner = ti.function_of("outer", "inner")
        assert inner is not None
        assert inner.is_nested is True
        # inner is treated as internal because it is nested
        assert inner.internal_only is True


class TestBuiltinReductions:
    def test_sum_float_list(self):
        assert var_type(infer("x = sum([1.0, 2.0, 3.0])"), "<module>", "x") == "double"

    def test_sum_int_list_left_untyped_on_overflow_risk(self):
        # sum([...]) over Python ints can overflow int32 at runtime even when
        # each literal fits, so it must stay un-annotated (soundness guard).
        assert var_type(infer("x = sum([1, 2, 3])"), "<module>", "x") is None

    def test_sum_memoryview(self):
        code = (
            "import numpy as np\n"
            "def f():\n"
            "    a = np.zeros(5)\n"
            "    s = sum(a)\n"
            "    return s"
        )
        ti = infer(code)
        info = ti.type_of("f", "s")
        assert info is not None and info.cython_type == "double"

    def test_min_int_list(self):
        assert var_type(infer("x = min([3, 1, 2])"), "<module>", "x") == "int"

    def test_max_float_list(self):
        assert var_type(infer("x = max([1.5, 2.5])"), "<module>", "x") == "double"

    def test_abs_int(self):
        assert var_type(infer("x = abs(-5)"), "<module>", "x") == "int"

    def test_abs_float(self):
        assert var_type(infer("x = abs(-5.5)"), "<module>", "x") == "double"

    def test_abs_of_untyped_value_left_alone(self):
        # a bare name we cannot type (module-level `y`) must not become typed
        assert var_type(infer("x = abs(y)"), "<module>", "x") is None


class TestComparisonBint:
    def test_compare_is_bint(self):
        ti = infer("x = a < b")
        assert var_type(ti, "<module>", "x") == "bint"

    def test_compare_of_typed_numerics_is_bint(self):
        code = "def f(a, b):\n    r = a + b > 0\n    return r"
        ti = infer(code)
        assert fn_type(ti, "<module>", "f") == "bint"


class TestStrMethodResults:
    def test_str_method_returns_str(self):
        assert var_type(infer('x = "hi".upper()'), "<module>", "x") == "str"

    def test_str_method_returns_bint(self):
        assert var_type(infer('x = "hi".isalpha()'), "<module>", "x") == "bint"

