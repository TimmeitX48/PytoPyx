"""``math`` functions called in C.

CPython's ``math.sin(x)`` calls ``sin`` of the C library and then looks for
errors.  The helpers here do the same without making objects: a finite result
is Python's result, anything else is left to the ``math`` module, which raises
the right exception or returns the infinity.

The last digit depends on the library, so it has to be the one Python uses.
On Windows that is ``ucrtbase.dll``; MinGW would link functions of its own.
The pointers are volatile because a compiler that knows the function replaces
calls (``pow(x, 2.0)`` by ``x * x``), and that changes the last digit as well.

Left out are functions CPython calculates itself: ``hypot``, ``dist``,
``gamma``, ``fsum``, and in old versions ``erf`` or ``asinh``.  Older
versions for Windows also have their own ``log1p`` and ``expm1`` (before 3.11)
and ``log2`` (before 3.12).
"""

from __future__ import annotations

from typing import Dict, Iterable, Tuple

#: functions of the C library -> number of arguments.
_LIBRARY = {
    **dict.fromkeys(
        "sin cos tan asin acos atan sinh cosh tanh exp expm1 log log2 log10 log1p".split(), 1),
    "pow": 2,
    "atan2": 2,
}
#: functions that are exact and the same everywhere.
_EXACT = {
    "sqrt": '''\
cdef inline double _ptp_sqrt(double x) except? -1:
    if x >= 0:
        return _ptp_c_sqrt(x)
    return _ptp_math.sqrt(x)
''',
    "fmod": '''\
cdef inline double _ptp_fmod(double x, double y) except? -1:
    if y != 0 and _ptp_isfinite(x) and _ptp_isfinite(y):
        return _ptp_c_copysign(_ptp_c_fmod(x, y), x)
    return _ptp_math.fmod(x, y)
''',
    "fabs": '''\
cdef inline double _ptp_fabs(double x) noexcept:
    return _ptp_c_fabs(x)
''',
    "copysign": '''\
cdef inline double _ptp_copysign(double x, double y) noexcept:
    return _ptp_c_copysign(x, y)
''',
    "radians": '''\
cdef inline double _ptp_radians(double x) noexcept:
    return x * (3.141592653589793238462643383279502884197 / 180.0)
''',
    "degrees": '''\
cdef inline double _ptp_degrees(double x) noexcept:
    return x * (180.0 / 3.141592653589793238462643383279502884197)
''',
}

#: ``math`` functions with a C version -> number of arguments.
FUNCTIONS: Dict[str, int] = {
    **_LIBRARY, "sqrt": 1, "fabs": 1, "radians": 1, "degrees": 1, "fmod": 2, "copysign": 2,
}
#: ``x ** n`` for a float and for a numpy float64, *n* being a constant.
FLOAT_POWER = "float_power"
NUMPY_POWER = "numpy_power"
#: the same for a numpy float32.
NUMPY_POWER4 = "numpy_power4"
PREFIX = "_ptp_"
_POWERS = {FLOAT_POWER: "pow", NUMPY_POWER: "pow", NUMPY_POWER4: "powf"}
#: larger exponents are left to Python.
MAX_EXPONENT = 1000

#: names of all helpers, each returns a C double.
HELPERS = frozenset(PREFIX + f for f in (*FUNCTIONS, *_POWERS))

_C_HEAD = '''\
    #if defined(_WIN32)
    #ifndef WIN32_LEAN_AND_MEAN
    #define WIN32_LEAN_AND_MEAN
    #endif
    #ifndef NOMINMAX
    #define NOMINMAX
    #endif
    #include <windows.h>
    #include <string.h>
    static void *_ptp_libm(const char *name) {
        HMODULE crt = GetModuleHandleA("ucrtbase.dll");
        /* Python had formulas of its own for these. */
        if (PY_VERSION_HEX < 0x030C0000 && !strcmp(name, "log2")) return NULL;
        if (PY_VERSION_HEX < 0x030B0000 && !strcmp(name, "log1p")) return NULL;
        if (PY_VERSION_HEX < 0x030B0000 && !strcmp(name, "expm1")) return NULL;
        return crt ? (void *)GetProcAddress(crt, name) : NULL;
    }
    #define _PTP_LIBM(name) _ptp_libm(#name)
    #else
    #define _PTP_LIBM(name) (&name)
    #endif
    #define _PTP_LIBM1(name, T) \\
        static T (*volatile _ptp_p_##name)(T) = 0; \\
        static CYTHON_INLINE T _ptp_c_##name(T x) { \\
            T (*f)(T) = _ptp_p_##name; return f ? f(x) : (T)NAN; }
    #define _PTP_LIBM2(name, T) \\
        static T (*volatile _ptp_p_##name)(T, T) = 0; \\
        static CYTHON_INLINE T _ptp_c_##name(T x, T y) { \\
            T (*f)(T, T) = _ptp_p_##name; return f ? f(x, y) : (T)NAN; }
'''

_FUNCTION1 = '''\
cdef inline double _ptp_{0}(double x) except? -1:
    cdef double r = _ptp_c_{0}(x)
    if _ptp_isfinite(r):
        return r
    return _ptp_math.{0}(x)
'''

_FUNCTION2 = '''\
cdef inline double _ptp_{0}(double x, double y) except? -1:
    cdef double r
    if _ptp_isfinite(x) and _ptp_isfinite(y):
        r = _ptp_c_{0}(x, y)
        if _ptp_isfinite(r):
            return r
    return _ptp_math.{0}(x, y)
'''

# float.__pow__ calls pow() with the absolute value of its first argument.
_FLOAT_POWER = '''\
cdef inline double _ptp_float_power(double x, int n) except? -1:
    cdef double r
    if x == 0 and n > 0:
        return x if n & 1 else 0.0
    if x != 0 and _ptp_isfinite(x):
        r = _ptp_c_pow(_ptp_c_fabs(x), n)
        if _ptp_isfinite(r):
            return -r if x < 0 and n & 1 else r
    return (<object>x) ** (<object>n)
'''

_NUMPY_POWER = '''\
cdef inline double _ptp_numpy_power(double x, int n) except? -1:
    cdef double r = _ptp_c_pow(x, n)
    if _ptp_isfinite(r):
        return r
    return _ptp_np_float64(x) ** (<object>n)
'''

_NUMPY_POWER4 = '''\
cdef inline float _ptp_numpy_power4(float x, int n) except? -1:
    cdef float r = _ptp_c_powf(x, <float>n)
    if _ptp_isfinite(r):
        return r
    return _ptp_np_float32(x) ** (<object>n)
'''


def support(used: Iterable[str]) -> str:
    """Cython code with the helpers for the functions *used*."""
    def types(name: str) -> Tuple[str, str]:
        ctype = "float" if name == "powf" else "double"
        return ctype, ", ".join([ctype] * _LIBRARY.get(name, 2))

    names = sorted(used)
    library = sorted({_POWERS.get(n, n) for n in names if n not in _EXACT})
    lines = ['cdef extern from *:\n    """\n    #include <math.h>\n']
    if library:
        lines.append(_C_HEAD)
    lines += [f"    _PTP_LIBM{_LIBRARY.get(n, 2)}({n}, {types(n)[0]})\n" for n in library]
    lines.append("    static void _ptp_load_libm(void) {\n")
    lines += [
        f"        _ptp_p_{n} = ({types(n)[0]} (*)({types(n)[1]}))_PTP_LIBM({n});\n"
        for n in library
    ]
    lines.append('    }\n    """\n    void _ptp_load_libm() noexcept\n')
    lines += [
        f"    {types(n)[0]} _ptp_c_{n}({types(n)[1]}) noexcept\n"
        for n in library
    ]
    lines.append('''\
    double _ptp_c_sqrt "sqrt" (double) noexcept
    double _ptp_c_fabs "fabs" (double) noexcept
    double _ptp_c_fmod "fmod" (double, double) noexcept
    double _ptp_c_copysign "copysign" (double, double) noexcept
    bint _ptp_isfinite "isfinite" (double) noexcept

cdef object _ptp_math = __import__("math")
_ptp_load_libm()

''')
    special = {FLOAT_POWER: _FLOAT_POWER, NUMPY_POWER: _NUMPY_POWER,
               NUMPY_POWER4: _NUMPY_POWER4, **_EXACT}
    lines += [
        special.get(n) or (_FUNCTION1 if _LIBRARY[n] == 1 else _FUNCTION2).format(n)
        for n in names
    ]
    return "".join(lines)
