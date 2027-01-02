# PytoPyx commands

[README](../README.md) · **English** · [Русский](commands_ru.md)

- [Command shape and flags](#command-reference-how-to-form-a-command)
- [Translator](#translator-default-command)
- [`build`: a native module](#build--compile-to-a-native-extension-pyd-so-on-linux-and-macos)
- [`embed`: a standalone program](#embed--build-a-standalone-executable)
- [Build cache](#build-performance-a-persistent-layered-cache)
- [Dependency collection, `install`, `libs`, `clean-temp`](#automatic-dependency-collection-on-by-default)
- [Protected assets](#protected-assets-gpak-v4)
- [Notes on `embed`](#notes-on-embed-semantics)

## Command reference: how to form a command

Every invocation has the same shape:

```text
python -m pytopyx [SUBCOMMAND] [POSITIONAL ARGS] [FLAGS]
```

- The **default (no subcommand)** is the *translator* (`python -m pytopyx in.py out.pyx`).
- The subcommands are `build`, `embed`, `compilers`, `install`, `libs`, `gui`, `clean-temp`, and `clean-cache`.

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
| `build`       | compile a `.py`/`.pyx` into a native `.pyd` (`.so` on Linux and macOS) |
| `embed`       | build a standalone `.exe` with interpreter + deps (Windows)     |
| `compilers` | list the C compilers that were found |
| `install`     | download PyPI libraries into the shared libs root for builds    |
| `libs`        | list / remove / upgrade installed libraries                    |
| `gui`         | open the window (only in the Windows download)                  |
| `clean-temp`  | remove temp dirs left by interrupted builds                     |
| `clean-cache` | delete the build cache                                          |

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
| `OUTPUT.pyx`, `-o`, `--output` | output `.pyx` file; defaults to `<input>.pyx` (positional) |
| `--no-write` | run the analysis and report, but write no file |
| `--log LOG` | detailed log file; defaults to `<output>.log` |
| `--no-log` | do not write a detailed log file at all |
| `--config JSON` | JSON config with `cdef extern` / `cimport` declarations to prepend |
| `--no-cdef-class` | disable automatic promotion of eligible classes to `cdef class` |
| `--exact` | type annotations never change the result, as in Python; also for `build` (see [Two modes](../README.md#two-modes)) |
| `--strict` | exit with status 1 if any construct was left untyped or skipped |
| `--quiet` | do not print the annotation summary to the console |
| `--verbose` | also print the detailed log lines to the console |
| `--speed` | tell which functions are calculated in C, for which types of arguments, and which lines stay in Python and why; also for `build` |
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

## `build` — compile to a native extension (`.pyd`, `.so` on Linux and macOS)

```bash
python -m pytopyx build api.py -o build     # compiles build\api.pyd
python -m pytopyx build hot.pyx --prefer gcc
python -m pytopyx build api.py --compiler C:\w64devkit\bin\gcc.exe
```

### `build` flags

| Flag | Meaning |
|------|---------|
| `INPUT` | input `.py` or `.pyx` file (positional, required) |
| `-o, --out DIR` | output directory for the module (default: `./build`) |
| `--prefer gcc\|cl` | preferred compiler kind when several are available (default `gcc`) |
| `--compiler PATH` | use this exact C compiler executable instead of auto-detection |
| `--exact` | do not rely on `float` annotations: behave as Python does even when an annotated value is really an int (see [Two modes](../README.md#two-modes)) |
| `--obfuscate` | rename internal Python names and mask strings before Cython (see [obfuscation](obfuscation.md)) |
| `--no-ccache` | compile again even if the same `.py` code was built before |
| `--speed` | tell which functions are calculated in C and why others are not (`.py` only) |

The `build` subcommand **auto-discovers a C compiler** on the machine:

1. the compiler named in the `PYTOPYX_CC` environment variable, if set;
2. **MinGW-w64 `gcc`** (64-bit) — on `PATH`, next to `pytopyx.exe`, and in the
   usual install folders on every drive: `w64devkit`, `mingw64`, `msys64`,
   `TDM-GCC-64`, Qt, Scoop, Chocolatey, winget, also in Downloads;
3. **MSVC `cl.exe`** — located through `vswhere` (Visual Studio install).

On Linux and macOS the order is `PYTOPYX_CC`, then `gcc`, `cc` and `clang` on `PATH`. The
headers of Python are needed too: `apt install gcc python3-dev` on Debian and
Ubuntu, `xcode-select --install` on macOS. The module is named as this Python expects, for example
`api.cpython-312-x86_64-linux-gnu.so`.

`python -m pytopyx compilers` lists what was found; `*` marks the default.

For MinGW, the Python DLL's import library is generated once with `gendef` +
`dlltool` (both ship with w64devkit) and cached under `%LOCALAPPDATA%\pytopyx`.

`pytopyx.compilers` is also a library API (`discover_compilers`,
`find_compiler`, `build_pyd(source, out_dir)`); `build_pyd` accepts either a
`.py` (translated first) or a ready-made `.pyx`.

---

## `embed` — build a standalone executable

Works on Windows only.

```bash
# recursively collect & compile everything main.py imports into dist\app.exe
python -m pytopyx embed main.py

# force a specific entry module (default: the first source)
python -m pytopyx embed --main app main.py

# dir (default): a portable folder   |  setup: also emit an installer script
python -m pytopyx embed --mode dir    main.py
python -m pytopyx embed --mode setup  main.py   # writes dist\setup.iss (Inno Setup)

# minimal complete example:
#   entry = run.py, output = dist\, exe named my-app, GUI
python -m pytopyx embed run.py -o dist \
    --exe-name my-app --windowed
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
| `--obfuscate` | rename internal Python names and mask strings before Cython (see [obfuscation](obfuscation.md)) |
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
# full-featured example (GUI with a packed frontend):
python -m pytopyx embed run.py -o dist \
    --data frontend --exe-name my-app --windowed \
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
- GC: once a day a build removes the entries not used for 30 days and, above
  1 GB, those unused for longest. `pytopyx clean-cache` deletes the whole cache.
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
* Versions whose `Requires-Python` excludes this Python are skipped, so an older
  version is installed if the newest one no longer supports it.
* Versions withdrawn by their author ("yanked") are skipped, unless you ask for one
  with `==`.
* An upgrade that fails leaves the installed version as it was.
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
python -m pytopyx embed run.py -o dist \
    --pack-assets --vpk-key "CHANGE_ME" \
    --data frontend --exe-name my-app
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
  temp folder, whose `file://` URI is returned instead. The folder is deleted
  when the program ends; if the program was killed, the next start deletes it.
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
is spawned. See [`native-api.md`](native-api.md) for the complete GPAK format and the
`unvpk`/`assetsrv` C ABI.
`_pytopyx_assets` honors the `PYTOPYX_ASSETS_DIR` env
var as an override for where the paks and DLLs live.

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
