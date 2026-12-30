# PytoPyx — Python to Cython converter

[Website](https://timmeitx48.github.io/) · **English** · [Русский](README_ru.md) · [Examples](#examples) · [Type inference](#what-it-infers) · [MIT](LICENSE)

PytoPyx turns a Python file (`.py`) into editable Cython source (`.pyx`).
It walks the Python abstract syntax tree (AST) to infer types and insert
Cython declarations. You can review and adjust the generated code before compiling it.

| Task | Command |
| --- | --- |
| Preview inferred types without writing a `.pyx` file | `python -m pytopyx example.py --no-write` |
| Convert Python to Cython | `python -m pytopyx example.py example.pyx` |
| Compile a Windows extension module (`.pyd`) | `python -m pytopyx build example.pyx` |
| Package a Windows `.exe` with the interpreter and dependencies | `python -m pytopyx embed main.py` |

## Python source obfuscation before Cython

Use this feature to protect intellectual property in your own code. Do not use it to
conceal malicious functionality. Choose **Python obfuscation** in the GUI or use
Python 3.9–3.13 with pytest installed for the CLI.

```bash
pytopyx project -o protected --level basic
pytopyx obfuscate app.py -o checked --level full --whitelist App,load
pytopyx build checked/app.py -o binaries --exact
```

For a single build step, select **Obfuscate before building** for a PYD, EXE or installer.
The equivalent CLI commands are

```bash
pytopyx build app.py -o binaries --exact --obfuscate
pytopyx embed main.py -o dist --obfuscate
```

The checkbox applies **strings** to project modules in memory before Cython translation.
Module names stay unchanged. No intermediate Python project is written. Use the
standalone obfuscation mode to run pytest or customize exclusions.

Start with **basic** for conservative renaming of locals and internal variables,
classes, functions and methods. Parameters, dataclass fields, decorated definitions,
literal `__all__` exports and names referenced in strings are preserved. A single
ambiguous use can reserve a name across the project. Public API changes require
`--rename-public`. Use `--whitelist` for dynamic access, plugins, serialization and external callers.

**strings** adds import-time XOR decoding of ordinary string literals. The embedded key
offers no secrecy. F-string text, annotations, match patterns and docstrings are kept.
**full** also renames eligible internal files imported via simple relative imports
such as `from ._impl import f`. Optional `--strip` removes docstrings and comments except
shebangs and encoding declarations. This changes `__doc__`.

Use an empty output directory outside the source tree. Keep the original sources for
debugging and rollback. Tracebacks show transformed names. The XOR decoder adds one line.
Every string becomes a variable of the module. A compiled module declares them in C, so
reading one is as fast as reading a literal.
Its implementation is in [string_obfuscation/xor.py](src/pytopyx/string_obfuscation/xor.py).

Only the selected tree is processed. Imports are never followed into system or
third-party libraries. Common virtual environments, site-packages, vendor, third_party,
build, dist, caches and symlinks are skipped. Separate any other vendored code first.
Other resources and tests are copied, so review the output before distributing it.

**Run only on trusted projects.** The Windows executables use the first `python.exe`
on `PATH` for pytest. Activate your project environment before starting PytoPyx.
Pytest runs with your privileges in two temporary
copies. A single input file `app.py` uses adjacent `test_app.py`, `app_test.py` and
`conftest.py`. Select the whole project for dependencies and other tests.
No passing baseline, failures or changed test outcomes prevent publication.
Mismatches produce a diff. Use `--no-test` to explicitly skip execution.
Tests cover only exercised paths. Reflection, string identity and metadata can change.
Check compiled binaries separately after the Cython step.

## Download

**[Download PytoPyx for Windows x64](https://github.com/TimmeitX48/PytoPyx/releases/latest)**

Unpack `pytopyx-<version>-win64.zip`. It contains two programs:

- `pytopyx-gui.exe`: the desktop app;
- `pytopyx.exe`: the command-line tool.

With Python 3.9 or newer you can install the command-line tool from [PyPI](https://pypi.org/project/pytopyx/):

```bash
pip install pytopyx
```

## Quick start

Use Python 3.9+ with a virtual environment activated. The last command translates
a [sample from this repository](tests/samples/bench/benchmarks.py) into `benchmarks.pyx` in the project root.

```bash
git clone https://github.com/TimmeitX48/PytoPyx.git
cd PytoPyx
python -m pip install -e ".[embed]"
python -m pytopyx tests/samples/bench/benchmarks.py benchmarks.pyx
```

Translation needs no C compiler. Installing with `[embed]` pulls in Cython and pefile.

`build_inputs` may trigger a `nothing could be typed` warning. PytoPyx still writes the file and leaves that function untyped.

## How does automatic type inference work?

Save this function as `example.py` and run `python -m pytopyx example.py example.pyx`.

```python
def sum_indices(n):
    total = 0.0
    for i in range(n):
        total += float(i)
    return total
```

Open `example.pyx` to see the two new declarations. The example below omits the generated comments and Cython directive.

```cython
def sum_indices(n):
    cdef double total
    cdef Py_ssize_t i
    total = 0.0
    for i in range(n):
        total += float(i)
    return total
```

PytoPyx infers `double` for the floating-point accumulator and `Py_ssize_t`
for the loop counter. The unannotated argument `n` stays a Python object.
To measure any speedup, compile the module and compare its results and runtime with the original function.

Type hints are not required: PytoPyx infers types from the code itself. In `.pyx` and `.pyd` builds, a `float` annotation on a function argument also turns it into a C `double`.

## Windows builds

Both `.pyd` and `.exe` builds require a C compiler. Unpack
[w64devkit for x64](https://github.com/skeeto/w64devkit/releases/latest) to `C:\w64devkit`
or install Visual Studio Build Tools with the C++ workload.
Run `python -m pytopyx compilers` to check detection.
The prebuilt `pytopyx.exe` already includes Cython and pefile.

On Linux and macOS `pytopyx build` makes a `.so` with gcc or clang. Install them with
`apt install gcc python3-dev` on Debian and Ubuntu, `xcode-select --install` on macOS. `.exe` builds need Windows.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/TimmeitX48/PytoPyx/master/docs/window-en-dark.png">
  <img width="1072" alt="PytoPyx" src="https://raw.githubusercontent.com/TimmeitX48/PytoPyx/master/docs/window-en-light.png">
</picture>

---

## Commands

```text
python -m pytopyx [SUBCOMMAND] [POSITIONAL ARGS] [FLAGS]
```

| Command | Purpose |
|---------|---------|
| `pytopyx in.py out.pyx` | translate `.py` → `.pyx` with inferred types |
| `pytopyx build hot.py -o build` | compile a module to `.pyd` (`.so` on Linux and macOS) |
| `pytopyx embed main.py -o dist` | build a standalone `.exe` with its dependencies (Windows) |
| `pytopyx compilers` | list the C compilers that were found |
| `pytopyx install NAME` | download PyPI libraries for builds |
| `pytopyx libs list` | list, remove or upgrade installed libraries |
| `pytopyx gui` | open the window (only in the Windows download) |
| `pytopyx clean-temp` | remove temp folders left by interrupted builds |

All flags, dependency collection, the build cache and protected assets are described in
[docs/commands.md](docs/commands.md).

---

## Desktop GUI (pytopyx-gui)

A window for people who would rather not use the command line. Choose the
program's main `.py` file, or drop it on the window, and pick what to build:

| Choice | Result |
|--------|--------|
| Application (.exe) | an `.exe` in a folder with everything it needs |
| Installer (.exe) | a single setup file (Inno Setup) |
| Extension module (.pyd) | a compiled module to import from Python |
| Cython source (.pyx) | a source file to edit by hand |

The right side lists the files the build will create, then shows its progress
and the result. The C compiler is found automatically; when there is none, the
window links to w64devkit. The interface is in
Russian or English, switched at the bottom of the window.

```text
python gui/entry.py            # from sources
dist\pytopyx\pytopyx-gui.exe   # packaged
pytopyx gui [app.py]           # the same from a terminal
```

The window itself is a Rust extension (`gui\native`, WebView2 through `wry`)
with a Svelte page compiled into it. Without `appkit.pyd` the GUI falls back to
a text console. The extension is looked up in `PYTOPYX_GUI`, next to the exe,
in `_libs\`, then in `tooling\`.

The repository has a ready `tooling\appkit.pyd` for 64-bit Python 3.12. To
rebuild it, for example for another Python version, run `build_all.ps1` (needs
Node.js, Rust and a C compiler):

1. `npm run build`: the page, `gui\native\frontend` → `gui\native\static`;
2. `cargo build --release` in `gui\native`;
3. copy `appkit.dll` → `tooling\appkit.pyd`;
4. `python exe\build.py`: `dist\pytopyx` with `pytopyx.exe` and `pytopyx-gui.exe`.

Flags: `-SkipFrontend`, `-SkipRust` (reuse `appkit.pyd`), `-SkipPython` (stop
after `appkit.pyd`), `-Smoke` (also open the real window in a test).

---

## Examples

### pywebview + pythonnet demo (`demo/json-viewer/`)

A small desktop JSON viewer (`webview` window rendering `frontend/index.html`,
`.NET` file dialogs routed through `pythonnet`'s `clr`). Because those libraries
import their native backends lazily, the auto-collector traces them
(`clr_loader` → `cffi` → `_cffi_backend`, `webview` → the winforms/edge platform
backend) and ships exactly what the exe needs at runtime — the default build
completes with a `_libs\` of ~40 MB / ~550 files instead of the ~120 MB /
~3600 files that whole-tree shipping produced, with no test or
foreign-platform modules.

```bash
# one-time install of the two libraries the demo imports
python -m pytopyx install webview clr

python -m pytopyx embed demo/json-viewer/run.py -o dist \
    --data demo/json-viewer/frontend --exe-name json-viewer

# GUI build: same app, no console window behind the window (PE subsystem 2)
python -m pytopyx embed demo/json-viewer/run.py -o dist \
    --data demo/json-viewer/frontend --exe-name json-viewer --windowed

# Protected variant: frontend ships encrypted in _resources\frontend\frontend.pak
# and is served over loopback HTTP (or extracted) at runtime.
python -m pytopyx embed demo/json-viewer/run.py -o dist \
    --pack-assets --vpk-key "CHANGE_ME" \
    --data demo/json-viewer/frontend --exe-name json-viewer
```

The run.py contract for an embedded app: the entry module seeds the native
libraries with a plain `import clr` and calls `main()` unconditionally; the app
locates its frontend next to the executable (`sys.executable` directory) rather
than via `__file__`.

---

## What it infers

The rule: **a C type is only used where it cannot change the result.** A name
gets one if every value ever assigned to it provably has that type, it is bound
before every use, and nothing (closures, `del`, `global`, `locals()`, `is`)
could observe the difference.

| Construct | Emitted |
|-----------|---------|
| local variable whose every value is a `float` (literals, `/`, `math.*`, `float()`, arithmetic with floats) | `cdef double x` |
| `for i in range(...)` counter not used after the loop, unless converting it to objects would cost more than it saves | `cdef Py_ssize_t i` |
| local int whose bounds are known (constants, `len()`, counters, `% n`, `n += 1`), unless it is mostly needed as an object | `cdef Py_ssize_t n` |
| local that is always a new `list` / `dict` / `set` / `str` display | `cdef list xs`, ... |
| `def f(a: float)` | `double a` (default mode only) |
| module-level function with annotated `float` arguments | `cpdef` (default mode only) |
| class with `self.x: float = ...` attributes | `cdef class` (default mode only) |
| `np.zeros(5)`, `np.zeros(len(xs))`, ... used only by element access | `cdef double[:] a` (default mode only) |

What is deliberately **not** typed:

* **Ints without known bounds.** Python ints never overflow, C ints do. `n *= 2`,
  `total += x` and `int(x)` stay Python ints, and arithmetic on typed ones goes
  back to Python where it could overflow. A loop is taken to run at most 2^48
  times.
* **Module variables**, because other modules read and write them.
* **Arguments without annotations.** `add(a, b)` may be called with strings.

Where Cython's own semantics differ (`//`, `%`, `**`, `max(0, x)`, `a or b` on C
numbers), the operand is written `<object>(x)`, so Python evaluates it.

### Arguments without annotations

The type of an argument is not known in advance. A function that calculates with
floating-point numbers gets a second body with C types and a check on entry:

```cython
if type(size) is int and -9007199254740991 <= size <= 9007199254740991:
    ...  # the fast variant
...      # the ordinary variant for any other arguments
```

The result is the same as in Python for all arguments. There is no second body
for generators, for functions that contain other functions, `lambda` or
`locals()`, and where it would gain nothing.

### numpy arrays in arguments

A function that goes through the elements of an array in a loop gets a body with
typed memoryviews. No annotations are needed: `a[i, j]` tells the number of
dimensions, and the array itself is checked on entry.

```cython
if _ptp_is_array(a, 'f', 2, -1, False) and _ptp_is_array(b, 'f', 2, -1, False):
    ...  # double[:, :]
...      # lists, other types, subclasses of ndarray
```

* Supported: `float64`, `float32`, `int64` and `int32`, one to four dimensions, any
  strides.
* `float32` and `int32` have bodies of their own (`float[:, :]`, `int[:, :]`) and are
  calculated like in numpy: `x + 0.1` stays a `float32`, sums of `int32` wrap around.
  This needs numpy 2, whose rules they follow. With numpy 1 the ordinary body runs.
* All float arrays of a call must have one type, and so must all int arrays. Otherwise
  the ordinary body runs.
* Values, their types (`numpy.float64`) and exceptions are the same as in Python.
  Division by zero gives `inf`, as in numpy. Only numpy's `RuntimeWarning`s are
  not issued.
* `a[y * w + x]` is calculated in C. The body then also requires dimensions and
  int arguments below 2^31.
* Contiguous arrays (`double[:, ::1]`) get one more body without index checks. It
  runs if the conditions found in the loops hold on entry, such as
  `n <= a.shape[0]`. Otherwise every index is checked, as in Python.
* Slices, method calls and `return a` use the array object itself.
* A number of the module that is assigned once (`WINDOW = 3`) is checked and read once,
  on entry. This needs a function that calls only builtins, `math` and numpy: nothing
  else could change the number meanwhile.
* `f, x, y = heappop(queue)` gives ints that can be indexes if the list never leaves the
  function and gets only tuples of ints written out there.

`python tooling/bench.py` compares the speed with CPython and with code typed by
hand. With `--old DIR --max-slowdown 1.4` it fails if a task got slower than with the
PytoPyx in `DIR`.

### Functions of `math`

`math.sqrt(x)` and `x ** 2` of a C number are calculated in C: `sqrt`, `sin`,
`cos`, `tan`, `asin`, `acos`, `atan`, `atan2`, `sinh`, `cosh`, `tanh`, `exp`,
`expm1`, `log` (one argument), `log2`, `log10`, `log1p`, `pow`, `fmod`, `fabs`,
`copysign`, `radians`, `degrees`.

* The result is the same to the last digit, because the function comes from the C
  library Python uses (`ucrtbase.dll` on Windows).
* A result that is not finite is left to Python, so `math.sqrt(-1.0)` raises the
  same exception.
* `hypot`, `floor`, `ceil` and the other functions are still called through Python.
* With default annotations `x ** 2` of a `float` local may differ in the last digit.

### Two modes

| | default (`pytopyx x.py`, `build`) | `--exact` and always in `embed` |
|---|---|---|
| `x: float` | a promise: becomes a C `double` | ignored, as in Python |
| result | equal for callers that keep the promise | the same as in Python |

Measured (gcc, Python 3.12), no annotations needed: a sum of floats in a loop
about 65x faster, the Mandelbrot set 48x, stepping a moving body 20x, Newton's
method 8x. Integer code gains 1.5x to 4x. Method calls on a class whose
attributes are annotated as `float` are 6x faster (1.2x with `--exact`). Code
dominated by library calls gains nothing.

### Limits of compiled code

* Compiled functions have no Python frames: `sys._getframe`, and
  `namedtuple`/`make_dataclass` created without `module=`, see the caller's
  module instead (pickling such classes fails).
* Cython keywords (`include`, `cdef`, `cimport`, ...) cannot be used as names; a
  warning tells which one to rename.
* `def f[T](x: T)` is compiled without its type parameters. Generic classes
  (`class A[T]`), `type X = ...` and functions that use `T` in their body are
  reported before the build. Use `TypeVar` and `Generic` there.
* `range(n)` with a typed counter raises `OverflowError` for `n` above 2**63.
* The experimental Rust backend still types ints as `i64`, see below.

---

## Optimization passes

* **Constant folding** of arithmetic on literals (`2 * 60` → `120`). Expressions
  that raise, produce `inf`/`nan`, or would become huge are left alone.
* **Dead stores**: a literal assignment directly overwritten by another literal
  assignment is dropped.
* **Direct iteration**: `for i in range(len(a))` over a typed array whose body
  only reads `a[i]` becomes `for v in a`.

---

## Classes: automatic `cdef class`

A class with `float`-annotated instance attributes becomes a Cython extension
type; the attributes are C doubles, everything else still works as before
(other attributes, weak references, access from outside):

```python
class Point:
    def __init__(self, x: float):
        self.x: float = x
    def scale(self, k: float):
        self.x = self.x * k
```

```pyx
cdef class Point:
    cdef public double x  # inferred: double (explicit annotation 'float')
    cdef dict __dict__
    cdef object __weakref__
```

It stays a plain `class` (with a warning that says why) when it has base
classes, decorators, class variables, special methods whose behaviour differs,
is subclassed or modified in the module, or assigns something other than a
float to such an attribute. `--no-cdef-class` disables this, `--exact` too.

---

## C integration: `cdef extern` / `cimport`

A plain `.py` file has no C declarations to infer from, so the tool takes them
from an optional JSON config supplied with `--config`.  Example
`external.json`:

```json
{
  "cimport": ["libc.math cimport sin, cos"],
  "extern_headers": [
    {"header": "math.h",
     "declarations": ["double sin(double x)", "double cos(double x)"]}
  ]
}
```

The rendered prelude is prepended to the generated `.pyx` *before* the Python
source, so `cdef extern` / `cimport` declarations are visible to the whole
module.  Entries are emitted verbatim (they are trusted Cython declarations).

---

## Function keyword: `def` / `cpdef` / `cdef`

A function becomes `cpdef` if it is at module level, has at least one `double`
argument, and contains nothing Cython forbids there (decorators, `*args`,
keyword-only or positional-only parameters, `yield`, nested functions). It is
declared `cpdef double` only if every path returns a float. All others stay
`def`; their locals are typed all the same.

The integration tests run the same source as Python and compiled, and compare
every result (`tests/integration/test_python_equivalence.py`).

---

## Project layout

```
PytoPyx/
├── src/pytopyx/
│   ├── __init__.py        # public API exports
│   ├── models.py          # TypeInfo / FunctionInfo / Annotation dataclasses
│   ├── prover.py          # AST pass 1: ProvenTypes (which names may be C types)
│   ├── arrays.py          # second function bodies for numpy array arguments
│   ├── dense.py           # bodies without index checks for contiguous arrays
│   ├── libm.py            # math functions called in C
│   ├── boxing.py          # keeps Python semantics where C arithmetic differs
│   ├── inferencer.py      # type heuristics of the Rust backend
│   ├── cythonsafe.py      # rewrites Python syntax Cython does not accept
│   ├── generator.py       # AST pass 2: PyxGenerator (emits .pyx source)
│   ├── optimize.py        # constant folding, dead-stores, direct iteration
│   ├── translator.py      # Translator orchestrator
│   ├── cli.py             # argparse CLI (translate, build, embed subcommands)
│   ├── __main__.py        # python -m pytopyx
│   ├── imports.py         # ModuleResolver (numpy / local-module / unknown)
│   ├── config.py          # cdef extern / cimport prelude from JSON config
│   ├── nativeio.py        # PE/DLL import-table tracing + caching
│   ├── compilers/         # gcc/cl discovery, .pyx -> .pyd, and exe embedding
│   │   ├── __init__.py    # public API re-exports
│   │   ├── discovery.py   # compiler detection, PythonEnv, source helpers
│   │   ├── toolkit.py     # shared low-level build helpers + ccache
│   │   ├── pyd_build.py   # build .pyd extensions / packages
│   │   ├── rust_build.py  # build .pyd via Rust/PyO3 (cargo or maturin)
│   │   └── embed_build.py # build a fully embedded standalone exe
│   ├── loggers.py         # concise console + detailed .log file logging
│   ├── rustgen.py         # Rust/PyO3 backend: lib.rs generator (hot + slow)
│   └── backends.py        # backend seam (Cython + Rust/PyO3)
├── translator.py          # thin root wrapper (supports the documented CLI)
├── tests/
│   ├── test_inferencer.py
│   ├── test_generator.py
│   ├── test_translator.py
│   ├── test_cli.py
│   ├── test_backends.py
│   ├── test_imports.py
│   ├── test_classes.py
│   ├── test_config.py
│   ├── test_nativeio.py
│   ├── test_embed_auto.py
│   ├── test_ccache.py
│   ├── samples/           # example .py inputs for end-to-end tests
│   ├── integration/test_cython_compile.py   # real `cython -3` compile checks
│   └── integration/test_embed.py            # real exe build (embed) checks
├── exe/                     # PytoPyx built with itself
│   ├── entry.py             # pytopyx.exe entry point
│   └── build.py             # dist\pytopyx: both programs in one folder
├── gui/                     # desktop GUI (self-hosting)
│   ├── entry.py             # pytopyx-gui.exe entry point
│   ├── pytopyx_gui/         # the app + bridge to the native window (appkit.pyd)
│   └── native/              # the window: Rust sources, Svelte page
├── tooling/                 # native tools (vpk/unvpk/assetsrv), Inno Setup
│   └── vpk_packer/          # Rust sources of the native tools, build.ps1
├── demo/json-viewer/        # example app for `embed`
├── docs/commands.md         # all commands and flags
├── docs/native-api.md       # GPAK format and native DLL C ABI
├── pytest.ini
├── pyproject.toml
└── requirements.txt
```

### Pipeline

```
input.py ──ast.parse──▶ Module AST ──ModuleResolver (pass 0)──▶ imports map
                                                                    │
                                                                    ▼
                        fold_constants + eliminate_dead_stores (pass 0.5)
                                                                    │
                                                                    ▼
                                          TypeInferencer ◀── (uses imports)
                                                                    │
                                                                    ▼
                                    iterative_loops (direct iteration) ──┐
                                                                    │      │
                                                                    ▼      ▼
                    PyxGenerator ◀── (annotated AST reused)
                                                                    │
                                                                    ▼
                           annotated .pyx + report of applied annotations
```

#### Import resolution

`ModuleResolver` (see `src/pytopyx/imports.py`) inspects the file's imports so
the inferencer knows what expressions mean:

* **numpy** — recognized by qualified name (`import numpy as np`,
  `from numpy import zeros`), so `np.zeros(...)` and the bare `zeros(...)`
  form both become typed memoryviews. It is never opened on disk.
* **local modules** — a `.py` file found next to the source is parsed (AST
  only) and its function signatures are reused, so `helpers.compute(a, b)`
  and `from helpers import compute` give typed results. Only the first
  import level is resolved (no transitive recursion).
* **stdlib** — recognized without touching disk.
* **unknown** — anything else (third-party, missing) is reported as `unknown`
  and left untouched; the tool never crashes and the `.pyx` stays valid.

---

## Testing

```bash
.venv\Scripts\python.exe -m pytest
```

The suite covers **17+ required patterns**:

1. module variables stay Python objects
2. function with `float` arguments (`cpdef double f(double a, double b)`)
3. range loop (`cdef Py_ssize_t i`)
4. NumPy arrays (`cdef double[:]`, `cdef double[:, :]`)
5. nested functions (both stay `def`)
6. un-inferable types left untouched & still valid
7. CLI + root-script invocation end-to-end
8. import resolution (numpy by name, local cross-module signatures, unknown
   imports skipped without crashing)
9. classes → `cdef class` when eligible, plain `class` otherwise
10. `cdef extern` / `cimport` prelude from a JSON config
11. logging: concise console + detailed `.log` file, `--strict` CI check
12. structured control flow (`try`/`except`/`else`/`finally`, `with`, `match`,
    `raise`) emitted with correct indentation and Cython-valid `cdef` placement
13. object-safe type inference (`Path(...) / "x"` never becomes `str`)
14. compiler auto-discovery + an end-to-end `.pyx -> .pyd` build (skipped when
    no C compiler or Cython is present)
15. semantic equivalence: generated `.pyd` values match CPython for `%`, `//`,
    `/`, `**` edge cases, defaults, posonly/kwonly, and numpy accumulators
16. optimization passes: constant folding, dead-store elimination, typed
    subscripts/accumulators, direct-iteration rewrite and its safety guards
    (`tests/test_optimizations.py`)
17. standalone executable embedding: `build_embed` / the `embed` subcommand
    compile a project into a single runnable exe and **auto-collect all
    dependencies** (own modules embedded via `--embed-modules`; pure-Python
    libs shipped as bytecode under `_libs`; C extensions + native DLLs copied,
    `--mode dir|setup`, `--no-auto`; `tests/integration/test_embed.py`,
    `tests/test_embed_auto.py`, `tests/test_nativeio.py`)
18. persistent compile cache: hit/miss behaviour of the `.c`/`.o` layers and
    the PE import-table cache (`tests/test_ccache.py`, `tests/test_nativeio.py`)

The **integration** tests additionally run the real `cython -3` compiler over
every generated `.pyx` to prove validity. They require `Cython` + `numpy` and
are skipped automatically if those are missing. `tests/integration/test_stdlib.py` does
the same with modules of the standard library. On Linux and macOS the tests that build `.exe` files
are skipped; those that compare compiled modules with Python run there too.

CI also runs `ruff check .` (undefined names, unused variables), `cargo test --workspace`
in `tooling/vpk_packer` and `gui/native` on Windows, and compares the speed of the
generated modules with that of the previous version.

---

## Setup

Create and prepare the virtualenv:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[all]"
```

The `all` extra installs `pytest`, `pytest-cov`, `Cython`, `numpy` and `pefile`
for tests and builds.

---

## Architecture: Rust/PyO3 backend

`src/pytopyx/backends.py` defines a `Backend` protocol with two implementations:

* `CythonBackend` — the default (emits `.pyx`).
* `RustPyO3Backend` — emits a PyO3 `lib.rs` (`src/pytopyx/rustgen.py`) that
  builds a native `.pyd` through a plain `cargo build --release` (PyO3's
  `extension-module`, interpreter located via `PYO3_PYTHON`) — or, when only
  `maturin` is present, through `maturin build` with the wheel unpacked for the
  extension module.

The backend is **hybrid**, mirroring how numpy/scipy ship C speedups next to
Python code:

* *hot* functions — pure arithmetic over typed locals, `range`/`while` loops,
  `if`/`elif`/`else`, comparisons — are compiled natively with `i64`/`f64`/
  `bool` locals driven by the same typed IR the Cython generator uses;
* everything else (calls, subscripts, strings, dynamic dispatch) is
  re-exported through a `(*args, **kwargs)` proxy onto a verbatim
  `_<stem>_slow.py` copy shipped next to the `.pyd`, so the compiled module
  keeps **full** Python semantics even when only part of it is hot.

```bash
pytopyx rust src/heat.py -o build     # -> build/heat.pyd [+ build/_heat_slow.py]
python -c "import heat; print(heat.solve(...))"
```

Semantic trade-offs (shared with Cython's typed `int`/`double`):

* `int` locals are `i64`: huge values and overflow differ from CPython.
* `/` always widens to `f64` (true division); integer `//` and `%` use
  CPython-sign emulation (`_pytopyx_pdiv`/`_pytopyx_pmod`).
* Integer `//`/`%` compile natively only for a provably non-zero constant
  divisor (Rust would panic instead of raising `ZeroDivisionError`); floating
  `/` on zero yields `inf` like compiled Cython.
* `while`, `yield`, generators, `try`/`with`, `#[pyclass]` classes and numpy
  memoryviews are not compiled yet — they simply fall back to the slow module.

Selectable by name through the same seam:

```python
from pytopyx import Translator

# default
t = Translator(backend="cython")
t = Translator(backend="rust")
```

Requires a Rust toolchain (`cargo`, from https://rustup.rs); PyO3 and its
build deps are pulled from crates.io on the first build (network needed that
once).

---

## Public API

```python
from pytopyx import Translator, TypeInferencer, PyxGenerator

translator = Translator(backend="cython")
annotations = translator.translate("input.py", "output.pyx")
print(translator.result_source)         # the generated Cython source
print(annotations)                       # [Annotation(name=..., cython_type=...), ...]
```

## License

PytoPyx is released under the [MIT License](LICENSE). Inno Setup in
`tooling\inno\` comes under [its own license](tooling/inno/license.txt).
