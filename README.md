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

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/TimmeitX48/PytoPyx/master/docs/window-en-dark.png">
  <img width="1072" alt="PytoPyx" src="https://raw.githubusercontent.com/TimmeitX48/PytoPyx/master/docs/window-en-light.png">
</picture>

---

## Command reference: how to form a command

Every invocation has the same shape:

```text
python -m pytopyx [SUBCOMMAND] [POSITIONAL ARGS] [FLAGS]
```

- The **default (no subcommand)** is the *translator* (`python -m pytopyx in.py out.pyx`).
- The subcommands are `build`, `embed`, `compilers`, `install`, `libs`, `gui`, and `clean-temp`.

You can also run the legacy root wrapper `python translator.py ...` with the
same translator arguments.

### Flag basics

- Every flag is optional unless marked *required* below.
- Flags that take a value use the `--flag VALUE` form (`=` also works:
  `--out=build`).
- **Boolean flags** switch behaviour on; there is no `--no-WHATEVER` for every
  one of them (only `--no-auto`, `--no-write`, `--no-cdef-class`,
  `--no-ccache` exist and are listed where relevant).
- `--windowed` / `--console` are **mutually exclusive** (the GUI flag wins the
  category, `--console` restores the default).
- Repeatable flags like `--data` and `--skip-libs` may appear **multiple
  times**; each occurrence adds one item.
- Paths are resolved relative to the **current working directory**.
- All help is available inline: `python -m pytopyx --help`,
  `python -m pytopyx embed --help`, etc.

### Subcommand overview

| Subcommand    | Purpose                                                         |
|---------------|-----------------------------------------------------------------|
| *(none)*      | translate `.py` → `.pyx` with inferred type annotations         |
| `build`       | compile a `.py`/`.pyx` into a native `.pyd` extension module    |
| `embed`       | build a standalone `.exe` with embedded interpreter + deps      |
| `compilers` | list the C compilers that were found |
| `install`     | download PyPI libraries into the shared libs root for builds    |
| `libs`        | list / remove / upgrade installed libraries                    |
| `gui`         | open the window (only in the Windows download)                  |
| `clean-temp`  | remove temp dirs left by interrupted builds                     |

Environment variables that influence behaviour are listed beside the flags
they complement.

---

## Translator (default command)

```bash
# translate a file (writes <input>.pyx by default)
python -m pytopyx input.py output.pyx

# via the legacy root wrapper
python translator.py input.py output.pyx

# without writing a file, just report which annotations were applied
python -m pytopyx input.py --no-write

# fail (exit 1) if anything was left untyped/skipped (CI-friendly)
python -m pytopyx input.py --strict

# prepend C-library declarations (cdef extern / cimport) from a JSON config
python -m pytopyx input.py output.pyx --config external.json
```

### Translator flags

| Flag | Meaning |
|------|---------|
| `INPUT.py` | input Python source file (positional, required) |
| `OUTPUT.pyx` | output `.pyx` file; defaults to `<input>.pyx` (positional) |
| `--no-write` | run the analysis and report, but write no file |
| `--log LOG` | detailed log file; defaults to `<output>.log` |
| `--no-log` | do not write a detailed log file at all |
| `--config JSON` | JSON config with `cdef extern` / `cimport` declarations to prepend |
| `--no-cdef-class` | disable automatic promotion of eligible classes to `cdef class` |
| `--exact` | ignore type annotations, as Python does; also for `build` (see [Two modes](#two-modes)) |
| `--strict` | exit with status 1 if any construct was left untyped or skipped |
| `--quiet` | do not print the annotation summary to the console |
| `--verbose` | also print the detailed log lines to the console |
| `--version` | print the PytoPyx version and exit (also on `build`/`embed`/`clean-temp`) |

### Console vs. detailed log

By default the **console** prints only a short summary (annotation counts,
warnings, the applied annotations list). Everything detailed — every parse,
import classification, `cpdef` vs `def` decision, class promotion/fallback, and
warning — is written to a **`.log` file** (`<output>.log`, override with
`--log`, disable with `--no-log`). Use `--quiet` to silence the console and
`--verbose` to also print the detail on the terminal.

Example:

```bash
$ python translator.py bench.py bench.pyx
PytoPyx: generated bench.pyx from bench.py
  annotations: 4 (cdef-class 0, cdef-var 1, cpdef-func 1, arg 2, ret 0, loop-var 0)
  warnings: 1
    - function 'parse': nothing could be typed

Applied annotations:
  - add:a       [argument  ] double       #explicit annotation 'float'
  - add:b       [argument  ] double       #explicit annotation 'float'
  - add:total   [cdef-var  ] double       #every assigned value is a float
  - add:add     [cpdef-func] double       #function return value
  detailed log: bench.log
```

The generated `.pyx` carries inline `# inferred: <type> (<reason>)` comments:

```pyx
cpdef double add(double a, double b):
    cdef double total  # inferred: double (every assigned value is a float)
    total = a + b
    return total
```

---

## `build` — compile to a native extension (`.pyd`)

```bash
python -m pytopyx build api.py -o build     # compiles build\api.pyd
python -m pytopyx build hot.pyx --prefer gcc
python -m pytopyx build api.py --compiler C:\w64devkit\bin\gcc.exe
```

### `build` flags

| Flag | Meaning |
|------|---------|
| `INPUT` | input `.py` or `.pyx` file (positional, required) |
| `-o, --out DIR` | output directory for the `.pyd` (default: `./build`) |
| `--prefer gcc\|cl` | preferred compiler kind when several are available (default `gcc`) |
| `--compiler PATH` | use this exact C compiler executable instead of auto-detection |
| `--no-ccache` | compile again even if the same `.py` code was built before |

The `build` subcommand **auto-discovers a C compiler** on the machine:

1. the compiler named in the `PYTOPYX_CC` environment variable, if set;
2. **MinGW-w64 `gcc`** (64-bit) — on `PATH`, next to `pytopyx.exe`, and in the
   usual install folders on every drive: `w64devkit`, `mingw64`, `msys64`,
   `TDM-GCC-64`, Qt, Scoop, Chocolatey, winget, also in Downloads;
3. **MSVC `cl.exe`** — located through `vswhere` (Visual Studio install).

`python -m pytopyx compilers` lists what was found; `*` marks the default.

For MinGW, the Python DLL's import library is generated once with `gendef` +
`dlltool` (both ship with w64devkit) and cached under `%LOCALAPPDATA%\pytopyx`.

`pytopyx.compilers` is also a library API (`discover_compilers`,
`find_compiler`, `build_pyd(source, out_dir)`); `build_pyd` accepts either a
`.py` (translated first) or a ready-made `.pyx`.

---

## `embed` — build a standalone executable

```bash
# recursively collect & compile everything main.py imports into dist\app.exe
python -m pytopyx embed main.py

# force a specific entry module (default: the first source)
python -m pytopyx embed --main app main.py

# dir (default): a portable folder   |  setup: also emit an installer script
python -m pytopyx embed --mode dir    main.py
python -m pytopyx embed --mode setup  main.py   # writes dist\setup.iss (Inno Setup)

# minimal complete example:
#   entry = run.py, output = dist\, exe named json-viewer, winforms GUI
python -m pytopyx embed demo/json-viewer/run.py -o dist \
    --exe-name json-viewer --windowed
```

### `embed` flags

| Flag | Meaning |
|------|---------|
| `INPUT.py ...` | input `.py` files; first one (or `--main`) is the entry point (positional, required) |
| `-o, --out DIR` | output directory (default: `./dist`) |
| `--main MODULE` | which module is the entry point (default: first source) |
| `--mode dir\|setup` | `dir`: a folder with the exe, `_libs\` and the Python DLL (default). `setup`: additionally write an Inno Setup `setup.iss` that packages the dir result into one `setup.exe` |
| `--no-auto` | do **not** auto-collect dependencies; embed only the explicitly listed sources and ship no libraries |
| `--full-python` | ship the complete standard library; by default the extensions and development tools the program does not use are left out |
| `--system-python` | do not ship the Python runtime; the exe uses the standard library of a matching Python installed on the machine it runs on |
| `--data PATH` | extra asset (dir or file) to copy next to the exe, preserving its top-level name; the app resolves it at runtime relative to `sys.executable`. Python modules in it are compiled into the exe under their full name (`game/save.py` is `game.save`) and not copied. **Repeatable** (e.g. `--data frontend --data sounds`) |
| `--exe-name NAME` | name of the produced executable without extension (default: the entry module name, e.g. `app` → `app.exe`) |
| `--windowed` | link as a Windows **GUI** executable: no console window (PE subsystem 2 - WINDOWS) |
| `--console` | link as a **console** executable (default; PE subsystem 3 - CONSOLE); the counterpart of `--windowed` |
| `--skip-libs PKG` | module-name prefix to **never** ship or expand during auto-collection (e.g. `--skip-libs tornado --skip-libs gevent`). Prunes optional toolkits the app never uses; a hard top-level import of a skipped module is an auto-collection error. **Repeatable** |
| `--include PKG` | module or package to add although no import leads to it: a plugin, a module imported by a computed name, an optional part of a library. **Repeatable** |
| `--pack-assets` | pack every `--data` directory into `dist\_resources\<stem>\<stem>.pak` (GPAK v4: ChaCha20-Poly1305 + zstd) and ship the reader DLLs under a hidden `_resources\vpk\`. Unpacked `--data` copies are never written. The embedded `_pytopyx_assets` module also patches pygame loaders (image/font/mixer) so game asset paths read straight out of the paks in-process, and makes `open`, `os.stat`, `os.listdir` and `os.path.isfile/isdir/exists` see the packed files. C libraries that open files themselves, `os.scandir`, `os.walk` and `glob` do not see them |
| `--assets-mode serve\|extract\|none` | how the generated `_pytopyx_assets` module exposes the paks: `serve` = loopback HTTP server over `assetsrv.dll` (default); `extract` = materialize into a per-run temp dir via `unvpk.dll` and return a `file://` URI; `none` = disable paking entirely. The in-process pygame shim works in any mode |
| `--vpk-key KEY` | GPAK v4 encryption key (also: `PYTOPYX_VPK_KEY` env). Optional with `--pack-assets` — a fresh 256-bit key is auto-generated otherwise. The key ends up inside the program and can be extracted from it. **Use a fixed key for reproducible, relockable builds** |
| `--vpk VEXE` | path to the `vpk.dll` packer (default: `tooling\vpk.dll`, else a `target\release\` build; env `PYTOPYX_VPK`) |
| `--vpk-level N` | zstd compression level for paking (default: 9) |
| `--assets-dll DLL` | path to `assetsrv.dll` HTTP server (env `PYTOPYX_SERVE_DLL`) |
| `--vpk-dll DLL` | path to `unvpk.dll` GPAK reader (env `PYTOPYX_VPK_DLL`) |
| `--autodownload` | fetch missing libraries from PyPI and retry the collection |
| `--setup-iss FILE` | your own Inno Setup script for `--mode setup` instead of the generated one |
| `--strip-assets` | legacy no-op: packed builds never write unpacked `--data` copies (each pak ships as `_resources\<stem>\<stem>.pak`, nothing else) |
| `--vpk-no-hidden` | keep the shipped `_resources\vpk\` folder stable bits visible (default hides it with `FILE_ATTRIBUTE_HIDDEN\|SYSTEM`) |
| `--log PATH` | write the build log to PATH (default: no log file, diagnostics only to the console) |
| `--dump-imports PATH` | after auto-collection, write a JSON snapshot of every resolved module and its imports to PATH (imports.json). Use it when an import graph is not what it should be — e.g. assets reached via `__file__` instead of an import, or a package missing `__init__.py` |
| `--prefer gcc\|cl` | preferred compiler kind when several are available (default `gcc`) |
| `--compiler PATH` | use this exact C compiler executable instead of auto-detection |
| `--jobs N` | number of parallel Cython/gcc workers (default: CPU count; `1` disables parallelism) |
| `--no-ccache` | disable the persistent compile cache (`%LOCALAPPDATA%\pytopyx\cc`) and rebuild every module from scratch |

### Combining flags into a real command

A good habit when forming an `embed` command:

1. **Entry point** first: `embed main.py` (or `--main` for another module).
2. **Output location / name**: `-o dist --exe-name app`.
3. **Window flavor**: `--windowed` for a GUI app, nothing for a console app.
4. **Extra assets**: one `--data` per directory; add `--pack-assets
   --vpk-key KEY` if they must be encrypted.
5. **Optional pruning**: `--skip-libs` for optional stacks the app never uses.
6. If the auto-collection resolved something surprisingly — insert
   `--dump-imports imports.json` and inspect it.

```bash
# full-featured example (pywebview + pythonnet JSON viewer, GUI, packed frontend):
python -m pytopyx embed demo/json-viewer/run.py -o dist \
    --data demo/json-viewer/frontend --exe-name json-viewer --windowed \
    --pack-assets --vpk-key "CHANGE_ME"
```

---

## Build performance: a persistent, layered cache

The `embed` build pipeline has several expensive, **fully deterministic** steps
that were, until recently, re-executed from scratch on every run. Profiling a
warm build of a mid-size pygame game showed that *thinking* dominated, not compiling:

| Hot spot | Warm-build cost |
|----------|-----------------|
| `pefile` parsing of ~260 PE files (`_pyd`/`.dll` import tables) | ~254 s |
| per-component directory listings (`_on_disk_relative` / `iterdir`) | ~161 s |
| whole-package scans (`_plan_whole_package`, `_is_native_backed` `rglob`) | ~50–164 s |
| actual Cython + gcc compilation | ~30 s |

Three phases removed the waste by caching each layer on the *inputs it really
depends on* — never on paths or other circumstances:

- **Cython `.c` / compiler `.o`** are cached in `%LOCALAPPDATA%\pytopyx\cc`,
  keyed by SHA-256 of the exact inputs of each step (module source, Cython
  version, the `.pxd` closure, compiler fingerprint, flags).
- **PE import tables** are cached as JSON, keyed by `(path, size, mtime)` —
  a warm build re-reads the JSON instead of re-parsing every binary.
- **Filesystem scans** (`_lib_ship_plan`) are memoized with a cheap
  mtime signature (root + direct subdirectories), so unchanged packages are
  never re-walked.

Measured on a mid-size pygame game (cold = cache wiped, everything recompiled; warm =
nothing changed):

| Scenario | Before | After |
|----------|--------|-------|
| Cold (full compile from scratch) | 407 s | **120 s** |
| Warm (all caches hit) | 380 s | **~20 s** |

The result is **composed**, not overlapping: the three caches hide three
different pipeline layers. A warm build spends its remaining seconds on
genuinely new work (file copy, linking) instead of re-deriving known outputs.

### Cache mechanics

- Location: `%LOCALAPPDATA%\pytopyx\cc`, or `PYTOPYX_CCACHE_DIR` to override.
- Keys: SHA-256 of each step's inputs (content digests, not paths).
- GC: entries older than 30 days are swept automatically on subsequent builds.
- `--no-ccache` forces a from-scratch build (useful to measure cold builds,
  or when a toolchain change should not be trusted to cache entries).
- The compiler fingerprint (path, size/mtime, `-dumpversion`) is part of the
  `.o` key, so moving to a different gcc/cl rebuilds objects automatically.

---

## Automatic dependency collection (on by default)

`embed` walks your project's `import` statements (statically, via AST — it never
executes your code) and ships *everything* it finds, so the output runs
standalone from its folder:

* **Your own modules** → translated with Cython and **embedded into the exe**.
* **Pure-Python libraries** (stdlib + third-party, e.g. `json`, `flask`,
  `tkinter`'s pure parts) → copied as bytecode `.pyc` under `dist\_libs\`
  (standard library modules only when there is no `python312.zip`),
  reproducing each package's layout.
* **C extensions** (`numpy`, `sqlite3`, `_socket`, …) → the `.pyd`/`.so` is
  copied natively into `dist\_libs\`.
* **Native DLLs** those extensions need → traced and copied too, so the app runs
  on machines that have never installed Python.

The Python DLL (`python312.dll`) is always copied next to the exe, because CPython
on Windows ships as a DLL. A tiny generated bootstrap entry (`_pytopyx_bootstrap`)
roots `sys.path` at `dist\_libs\` at startup and then imports the real `main`.

### Native DLL tracing (`pefile`)

To discover the companion DLLs of a C extension, PytoPyx uses the optional,
pure-Python package [`pefile`](https://github.com/erocarrera/pefile) to read each binary's PE import table and copy every
non-system DLL it imports (recursively). System DLLs (`kernel32`, `api-ms-win-*`,
`ucrtbase`, `msvcrt`, …) are always skipped — Windows provides them.

* Install it for **most accurate** results: `pip install pefile`
* If it is not installed, PytoPyx falls back to copying the extension package's
  declared native library directory (`.libs` / `bin`) wholesale, plus any
  same-directory DLL whose name relates to the extension. It never copies
  sibling `.pyd` modules or unrelated DLLs, so a bare `sqlite3` exe ships just
  `_sqlite3.pyd` + `sqlite3.dll`, not the whole stdlib `DLLs` folder. Either way
  PytoPyx itself stays pure-Python.

### Unresolvable imports

The collector distinguishes **hard** imports (module top level) from **lazy /
optional** ones (inside `if`/`try`/function bodies). Many real packages —
pythonnet's `clr_loader`, `cffi`, pywebview — import platform-specific or heavy
dependencies only lazily (`.NET` namespaces, `AppKit`, Qt, …). So:

* a **hard** import that cannot be resolved (a typo, a missing module, a
  circular import) stops the build with a `CompilerError` that lists the names;
* a **lazy / optional** import is resolved when possible (its module is then
  shipped) and silently skipped when it does not exist on this platform —
  e.g. the Windows pywebview backend's `from System import *` is skipped, while
  `clr_loader` → `cffi` → `_cffi_backend` is discovered and shipped.

Shipped libraries are **module-granular**: only modules that the graph actually
reaches are emitted as bytecode (never whole package trees), plus every required
ancestor `__init__` and the non-Python data (`js/`, DLLs, …) of the affected
packages. The collector also prunes things that can never run, mirroring
Nuitka's anti-bloat behaviour:

* **Foreign platform backends** — pywebview ships one backend per OS; only the
  current platform's (`winforms`/`edgechromium`/`edgehtml`/`mshtml`/`cef`/`win32`
  on Windows) are followed, the rest (`qt` → the 145 MB PyQt5 tree, `gtk`,
  `cocoa`, `android`) are skipped.
* **Test trees** — any stdlib/site-packages module under a `test*` directory is
  dropped (`unittest`'s `test.support`, `gevent.testing`, …).
* **Optional packages** — a library often supports packages it does not need
  (Pillow → IPython and Qt, pydantic → Cython). An installed package is shipped
  if your program imports it, lists it in `requirements.txt` or
  `pyproject.toml` or names it in a string (`BeautifulSoup(x, "lxml")`), if the
  library requires it (`Requires-Dist`), if the library cannot load without it,
  or if it is a small extra of a library you import. The rest is left out and
  listed in the output; `--include PKG` adds it.
* **Development tools** — `pydoc`, `doctest`, `setuptools` and the like, unless
  something cannot load without them.

Imports by a constant name (`import_module("plugin")`) are followed. For a
computed name the build prints a warning with the line; add such modules with
`--include`. The names, versions and licenses of the shipped packages are kept,
so `importlib.metadata.version()` works.

Every skipped import is listed with its reason in the build's diagnostics
(console, or a log file when `--log PATH` is given).

### Installing third-party libraries (`install` / `libs`)

PytoPyx cannot `pip install` inside a packaged `pytopyx.exe` (no pip, no
compiler), so it ships its own tiny installer that talks to the **PyPI JSON
API** with the stdlib only and writes wheels straight into the app's build
search path:

```bash
python -m pytopyx install webview clr            # pywebview + pythonnet at their newest
python -m pytopyx install "pythonnet~=3.2"       # PEP 440 subset specifiers work
python -m pytopyx libs list                      # what the build will auto-include
python -m pytopyx libs remove six bottle         # drop distributions (files cleaned)
python -m pytopyx libs upgrade webview           # reinstall at the newest compatible
```

* Libraries land in `$PYTOPYX_LIBS_DIR` when set, else
  `%LOCALAPPDATA%\pytopyx\libs` — a flat site-packages-style folder with a
  `pytopyx-libs.json` manifest (version, checksum, owned files, source).
* Dependencies are resolved transitively (`requires_dist` with environment
  markers); `--no-deps` disables that.  A dependency with no usable wheel or
  sdist is skipped with a warning (the build will still complain if your code
  really needs it), while a *requested* package that cannot be fetched aborts.
* Wheel compatibility is scored per CPython tag
  (`cp312-cp312` > `cp312-abi3` > `py3-none-any`, stable-ABI wheels of older
  CPython versions, platform bonus for `win_amd64` vs `any`), so the real
  compiled wheel is preferred over a platform-independent "metawheel".
* Packages that only ship an sdist (e.g. `proxy_tools`) are installed from the
  source tarball when it exposes a clear importable package directory.
* Every `embed` build **auto-includes** the libs root (and re-collects the
  dependency graph when the manifest digest changes), so no flag is needed.
  `--autodownload` (in the GUI, "Download missing packages from PyPI") fetches any
  unresolvable top-level import on its own before compiling.

| Flag (install) | Meaning |
|----------------|---------|
| `--index URL`  | use a different JSON API root (mirror) instead of `https://pypi.org` |
| `--no-deps`    | install only the named distributions, no transitive resolution |
| `--upgrade`    | reinstall at the newest compatible version even if satisfied |

### Temp-directory hygiene

Every build works in a folder under the system temp
(`pytopyx_embed_*`, `pytopyx_pkg_*`, `pytopyx-implib-*`) that is deleted when
the build finishes. Runs that are killed (Ctrl+C, crash, forced reboot) may
leave those folders behind; on the next build any leftover older than 7 days is
swept automatically, and `pytopyx clean-temp` removes them on demand:

```bash
python -m pytopyx clean-temp            # remove leftovers > 7 days old
python -m pytopyx clean-temp --all      # remove every match, regardless of age
python -m pytopyx clean-temp --older-than 14
```

### `clean-temp` flags

| Flag | Meaning |
|------|---------|
| `--older-than DAYS` | only remove dirs older than DAYS days (default: 7) |
| `--all` | remove matching dirs regardless of age (also deletes dirs of builds that are currently running) |

---

## Protected assets (GPAK v4)

Assets given via `--data` are, by default, copied next to the exe as plain
readable files. To ship them as a single encrypted-and-compressed archive use
`--pack-assets`:

```bash
python -m pytopyx embed demo/json-viewer/run.py -o dist \
    --pack-assets --vpk-key "CHANGE_ME" \
    --data demo/json-viewer/frontend --exe-name json-viewer
```

Each `--data` directory is packed into `dist\_resources\<stem>\<stem>.pak` in
**GPAK v4** (zstd + ChaCha20-Poly1305: the file list and the files are encrypted and
authenticated, files are split into 256 KB blocks, so seeking in audio and video
does not unpack the whole file; data that does not compress is stored as is). Each pak sits in the folder named
after its data stem, and the unpacked source files are never copied into the
output.

**This is not strong protection.** The program has to decrypt its own files, so
the key is inside it, split into parts and assembled by `unvpk.dll`. That stops
people from simply opening the files, but anyone with enough skill can get the
key: the source code of the reader is public. Do not ship passwords, tokens or
other secrets this way.

```
dist\
  app.exe              ← app + generated _pytopyx_assets.py (holds the key)
  python312.dll
  _libs\               ← reachable third-party code (bytecode / C extensions)
  _resources\
    frontend\
      frontend.pak     ← GPAK v4, entries "frontend/index.html" (stem-prefixed)
    sounds\
      sounds.pak
    locale\
      locale.pak
    vpk\               ← HIDDEN+SYSTEM by default (--vpk-no-hidden keeps it visible)
      assetsrv.dll     ← HTTP server on 127.0.0.1 (serve mode)
      unvpk.dll        ← GPAK reader (extract mode / direct reads)
  setup.iss            ← (--mode=setup) now includes _resources\* too
```

How the frontend reaches the assets:

- **`--assets-mode serve` (default).** The generated `_pytopyx_assets`,
  compiled into the exe, loads `assetsrv.dll` via ctypes by name and calls
  `assetsrv_start(<pak folder>, key…, &port)`; it returns
  `http://127.0.0.1:<port>`. The app hands that base URL to `webview`, which
  then fetches `/frontend/index.html` etc. straight out of the pak — nothing is
  ever unpacked next to the exe. `assetsrv` is read-only (`GET`/`HEAD`), bound
  to loopback only, and refuses to start while a debugger is attached
  (`ERR_KEY`). Since each pak lives in its own `<stem>\` folder and the server
  scans a single directory, serve mode targets the payload of one pak;
  multi-pak apps should use `--assets-mode extract`.
- **`--assets-mode extract`.** A fallback for frontends glued to `file://`
  URLs: the paks are read through `unvpk.dll` and materialized into a per-run
  temp folder, whose `file://` URI is returned instead.
- **`--assets-mode none`.** No paking, no runtime module — the original
  `--data` behavior.

**Pygame in-process shim.** For pygame builds the assemble step
also compiles in `_pytopyx_assets.patch_pygame()`, which monkey-patches
`pygame.image.load`, `pygame.font.Font`, `pygame.mixer.Sound` and
`pygame.mixer.music.load` to consult the paks first (via `unvpk.dll`) and only
fall back to the real filesystem when a path is not packed. It activates
regardless of `--assets-mode` and is a no-op when the app does not use pygame.
This is what lets `--pack-assets` games play straight from their paks in
-process (the *extract* mode would otherwise materialize the whole tree to a
temp folder on every launch).

The native tools (`vpk.dll`, `unvpk.dll`, `assetsrv.dll`) ship
prebuilt in `tooling\`; their Rust sources are in `tooling\vpk_packer\` and
`tooling\vpk_packer\build.ps1` rebuilds them. The resolver
looks them up as `PYTOPYX_VPK` / `PYTOPYX_SERVE_DLL`/`PYTOPYX_VPK_DLL` env vars
→ explicit `--vpk`/`--assets-dll`/`--vpk-dll` flags → `tooling\` → a
`target\release\` build directory. Packing runs in-process through the
`vpk.dll` C ABI (`vpk_pack`, loaded via ctypes) — no `vpk.exe` child process
is spawned. See [`docs/native-api.md`](docs/native-api.md) for the complete GPAK format and the
`unvpk`/`assetsrv` C ABI.
`_pytopyx_assets` honors the `PYTOPYX_ASSETS_DIR` env
var as an override for where the paks and DLLs live.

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

## Notes on `embed` semantics

> **Note on `--embed` and the standard library.** `cython --embed` embeds only
> the modules you compile. Anything else your code needs at runtime (stdlib or
> third-party) is handled by the auto-collection above and shipped under
> `_libs\`. With `--no-auto` no libraries are copied, so the exe then relies on
> a Python install that provides them.

> **No Python needed on the target machine.** The output has the layout of the
> official embeddable CPython package: `python312.zip` (the standard library as
> bytecode), `vcruntime140*.dll` and `python312._pth`, which pins `sys.path` and
> `sys.prefix` to the exe's directory, so an installed Python is neither needed
> nor picked up. Extensions and development
> tools the program does not use (OpenSSL in a program without networking and
> hashes, for instance) are left out; `--full-python` ships everything. If the
> program imports modules by name (`importlib`, `eval`) or uses third-party
> `.pyd` files, the library is always complete. Copy the whole folder. `--system-python` restores the old
> behaviour (use the standard library of an installed Python).

> **`__file__`** of an embedded module is `<exe dir>\<package>\<module>.py`. The
> file does not exist, but data copied with `--data` is found relative to it.

> **DLLs outside `site-packages`** that a wheel installs under
> `<prefix>\share` (Kivy's SDL2, GLEW and ANGLE) are shipped to `share\`.

### Kivy

```bash
python -m pytopyx embed main.py --exe-name MyGame --windowed --data data
```

Kivy tries many optional libraries. Those your program does not use are left out;
add the ones it needs with `--include` (`--include pillow`).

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
the same with modules of the standard library.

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
